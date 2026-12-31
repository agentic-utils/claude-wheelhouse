"""A doc opened in the browser (#436): a local HTTP server that renders a doc's markdown as
a full HTML page, and the opener that shows it in the default browser.

The server binds 127.0.0.1 on a random port, started on first use (DocServer.url). Every
URL starts with a random per-process token. It serves only the docs the wheelhouse has
published (DocServer.url gives each a short id), never a path from the request: a doc's page
(/<token>/<id>/), its stamp (?stamp, polled by the page, which reloads when it changes), and
files under the doc's own directory (its images and relative links), none in a dot directory.
No directory listings. The doc's text comes from `read` (the app's, through the client, so a
module's doc stays under its doc root); its directory's files are read from this machine.

Never imports Textual.
"""

import html
import http.server
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import threading
import urllib.parse
import webbrowser
from collections.abc import Callable

from markdown_it import MarkdownIt

MERMAID = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs"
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
TASK = re.compile(r"<li>(<p>)?\[([ xX])\] ")


def to_html(md: str) -> str:
    """A doc's markdown as HTML: GitHub's tables, strikethrough and task lists, and a mermaid
    fence as a <pre class="mermaid"> for the mermaid script to draw."""
    out = MD.render(md)
    out = TASK.sub(lambda m: f'<li class="task">{m[1] or ""}<input type="checkbox" disabled'
                             f'{" checked" if m[2] != " " else ""}> ', out)
    return out.replace('<pre><code class="language-mermaid">', '<pre class="mermaid"><code>')


def page(title: str, path: str, md: str, stamp: str | None, nonce: str, warn: str = "") -> str:
    """A doc's whole page: its title, its path, a warning if any, the doc, and the script
    that reloads it when its stamp changes (none without one), and draws its mermaid diagrams, if it has any."""
    body = to_html(md)
    mermaid = (f'<script type="module" nonce="{nonce}">import mermaid from "{MERMAID}";'
               'mermaid.initialize({startOnLoad: false, theme: matchMedia("(prefers-color-scheme: dark)")'
               '.matches ? "dark" : "default"}); mermaid.run({querySelector: "pre.mermaid"});</script>'
               if 'class="mermaid"' in body else "")
    poll = (f'<script nonce="{nonce}">const stamp = {stamp!r}; setInterval(async () => {{ try {{'
            f' const r = await fetch("?stamp"); if (r.ok && (await r.text()) !== stamp) location.reload();'
            f' }} catch (e) {{}} }}, {POLL_MS});</script>' if stamp is not None else "")
    warning = f'<p class="warn">{html.escape(warn)}</p>' if warn else ""
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><style>{CSS}</style></head>'
            f'<body><main><p class="meta">{html.escape(path)}</p>{warning}{body}</main>{mermaid}{poll}</body></html>')


def csp(nonce: str) -> str:
    return (f"default-src 'none'; img-src 'self' data: https:; style-src 'unsafe-inline'; "
            f"script-src 'nonce-{nonce}' https://cdn.jsdelivr.net; connect-src 'self'")


def under(root: str, rel: str) -> str | None:
    """rel's file, if it's a regular file under root and in no dot directory (a dotfile, .git,
    .ssh): its real path; None otherwise."""
    parts = [p for p in rel.split("/") if p]
    if not parts or any(p.startswith(".") for p in parts):
        return None
    root = os.path.realpath(root)
    real = os.path.realpath(os.path.join(root, *parts))
    if os.path.commonpath([root, real]) != root or not os.path.isfile(real):
        return None
    return real


class DocServer:
    """The docs published to the browser, and the server that shows them. `read(key)` gives
    a published doc as {title, path, text, stamp, warn}, or None if it can't be shown; it is
    called on the server's thread."""

    def __init__(self, read: Callable[[tuple], dict | None]):
        self.read = read
        self.token = secrets.token_urlsafe(16)
        self.ids: dict[tuple, str] = {}
        self.keys: dict[str, tuple] = {}
        self.server: http.server.ThreadingHTTPServer | None = None
        self.lock = threading.Lock()

    def url(self, key: tuple) -> str:
        """The doc's page, the server started if it isn't yet, the doc published if it isn't."""
        with self.lock:
            if key not in self.ids:
                self.ids[key] = id_ = secrets.token_urlsafe(6)
                self.keys[id_] = key
            if self.server is None:
                self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
                self.server.daemon_threads = True
                threading.Thread(target=self.server.serve_forever, name="doc-server", daemon=True).start()
            return f"http://127.0.0.1:{self.server.server_port}/{self.token}/{self.ids[key]}/"

    def close(self) -> None:
        with self.lock:
            if self.server is not None:
                self.server.shutdown()
                self.server.server_close()
                self.server = None

    def respond(self, target: str) -> tuple[int, str, bytes, str]:
        """A request's (status, content type, body, nonce): a published doc's page or stamp,
        or a file under its directory; 404 for anything else."""
        parsed = urllib.parse.urlsplit(target)
        parts = urllib.parse.unquote(parsed.path).split("/", 3)   # "", token, id, rest
        missing = (404, "text/plain", b"Not found", "")
        if len(parts) < 4 or not secrets.compare_digest(parts[1], self.token) or parts[2] not in self.keys:
            return missing
        doc = self.read(self.keys[parts[2]])
        if doc is None:
            return missing
        if parts[3] == "":
            if parsed.query == "stamp":
                return 200, "text/plain", str(doc["stamp"]).encode(), ""
            nonce = secrets.token_urlsafe(12)
            text = page(doc["title"], doc["path"], doc["text"], str(doc["stamp"]), nonce, doc.get("warn", ""))
            return 200, "text/html; charset=utf-8", text.encode(), nonce
        found = under(os.path.dirname(doc["path"]), parts[3])
        if found is None:
            return missing
        if found.endswith(".md"):   # a doc it links to, rendered too, but not followed (no stamp)
            with open(found, encoding="utf-8", errors="replace") as f:
                nonce = secrets.token_urlsafe(12)
                text = page(os.path.basename(found), found, f.read(), None, nonce)
            return 200, "text/html; charset=utf-8", text.encode(), nonce
        with open(found, "rb") as f:
            return 200, mimetypes.guess_type(found)[0] or "application/octet-stream", f.read(), ""

    def handler(self):
        server = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    status, kind, body, nonce = server.respond(self.path)
                except Exception:   # the app gone, or the file unreadable: not this thread's death
                    status, kind, body, nonce = 503, "text/plain", b"Unavailable", ""
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if nonce:
                    self.send_header("Content-Security-Policy", csp(nonce))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass   # the TUI owns the terminal

        return Handler


def open_url(url: str) -> None:
    """The URL in the default browser: on WSL by wslview, else explorer.exe (Windows' own
    browser, which reaches the server through WSL's localhost forwarding), else Python's
    webbrowser. Never PowerShell."""
    for program in ("wslview", "explorer.exe"):
        if found := shutil.which(program):
            subprocess.Popen([found, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return
    webbrowser.open(url)
