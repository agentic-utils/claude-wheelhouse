"""A doc opened in the browser (#436): mdserve's rendering, its server's refusals, the
opener's choice, and Alt+Shift+B in the app."""

import asyncio
import os
import threading
import urllib.request

import pytest

from claude_wheelhouse import mdserve
from claude_wheelhouse.tui import WheelhouseApp
from test_docs_section import DOC, doc, select, until   # noqa: F401 (doc: the fixture)


@pytest.mark.parametrize("md, wanted, desc", [
    ("| a | b |\n|---|---|\n| 1 | 2 |\n", "<table>", "a table"),
    ("```py\nx = 1\n```\n", '<code class="language-py">', "a fenced block keeps its language"),
    ("- [x] done\n- [ ] to do\n", '<li class="task"><input type="checkbox" disabled checked> done',
     "a task list's ticked box"),
    ("- [ ] to do\n", '<input type="checkbox" disabled> to do', "an unticked box"),
    ("- [x] a\n\n- [ ] b\n", '<li class="task">\n<p><input type="checkbox" disabled checked> a', "a loose task list"),
    ("```mermaid\ngraph TD; A-->B\n```\n", '<pre class="mermaid">graph TD; A--&gt;B\n</pre>\n',
     "a mermaid fence: its source alone, escaped, as mermaid reads it"),
    ("<script>alert(1)</script>\n", "&lt;script&gt;", "raw HTML shown as text, never run"),
    ("[x](javascript:alert(1))\n", "[x](javascript:alert(1))", "a javascript: link isn't made a link"),
    ("~~gone~~\n", "<s>gone</s>", "strikethrough"),
])
def test_to_html(md, wanted, desc):
    assert wanted in mdserve.to_html(md), desc


@pytest.mark.parametrize("stamp, mermaid, wanted, unwanted, desc", [
    ("1:2", False, ['const stamp = "1:2"', 'fetch("?stamp")'], ["mermaid.min.js"], "polls its stamp"),
    ("</script>", False, ['const stamp = "<\\/script>"'], [], "a stamp can't close the script"),
    (None, False, [], ["?stamp"], "no stamp: no poll"),
    ("1:2", True, [f'src="{mdserve.MERMAID}" integrity="{mdserve.MERMAID_SRI}"', 'nonce="N"'], [],
     "the pinned mermaid script, by its hash, only when drawn"),
])
def test_page(stamp, mermaid, wanted, unwanted, desc):
    md = "# T\n\n" + ("```mermaid\ngraph TD; A-->B\n```\n" if mermaid else "")
    out = mdserve.page("<T>", "/d/x.md", md, stamp, "N")
    assert "<title>&lt;T&gt;</title>" in out
    assert all(w in out for w in wanted) and not any(u in out for u in unwanted), desc


def test_csp_lets_in_only_the_pinned_mermaid():
    policy = mdserve.csp("N")
    assert f"script-src 'nonce-N' {mdserve.MERMAID};" in policy and "img-src 'self' data:;" in policy
    assert "@13.0.0/" in mdserve.MERMAID, "an exact version"


@pytest.fixture
def served(tmp_path):
    """A DocServer publishing one doc, docs/plan.md, with pictures, a dotfile, a linked doc,
    other files and symlinks beside it, and a secret outside its directory; not started
    (respond is called directly, as if on port 1)."""
    docs = tmp_path / "docs"
    (docs / "img").mkdir(parents=True)
    (docs / ".ssh").mkdir()
    (docs / "plan.md").write_text("# Plan\n")
    (docs / "img" / "a.png").write_bytes(b"PNG")
    (docs / "img" / "b.JPG").write_bytes(b"JPG")
    (docs / ".ssh" / "id.png").write_text("key")
    (docs / "other.md").write_text("# Other\n")
    (docs / "UPPER.MD").write_text("# Upper\n")
    (docs / "creds.json").write_text("{}")
    (tmp_path / "secret.png").write_text("secret")
    os.symlink(tmp_path / "secret.png", docs / "out.png")
    os.symlink(docs / ".ssh" / "id.png", docs / "hidden.png")
    shown = {"title": "M1 · Plan", "path": str(docs / "plan.md"), "text": "# Plan\n", "stamp": "5:7"}
    server = mdserve.DocServer(lambda key: shown if key == ("item", "s", "M1") else None)
    server.ids[("item", "s", "M1")], server.keys["abc"] = "abc", ("item", "s", "M1")
    server.keys["gone"] = ("item", "s", "M9")
    server.port = 1
    return server


@pytest.mark.parametrize("path, host, status, body, desc", [
    ("/{t}/abc/", "127.0.0.1:1", 200, b"<h1>Plan</h1>", "the doc's page"),
    ("/{t}/abc/", "localhost:1", 200, b"<h1>Plan</h1>", "by localhost too"),
    ("/{t}/abc/?stamp", "127.0.0.1:1", 200, b"5:7", "its stamp, polled"),
    ("/{t}/abc/img/a.png", "127.0.0.1:1", 200, b"PNG", "a picture beside it"),
    ("/{t}/abc/img/b.JPG", "127.0.0.1:1", 200, b"JPG", "a picture's suffix in capitals"),
    ("/{t}/abc/other.md", "127.0.0.1:1", 200, b"<h1>Other</h1>", "a doc it links to, rendered"),
    ("/{t}/abc/UPPER.MD", "127.0.0.1:1", 200, b"<h1>Upper</h1>", "a .MD rendered too"),
    ("/{t}/abc/", "evil.example:1", 404, b"Not found", "another Host (DNS rebinding)"),
    ("/{t}/abc/", None, 404, b"Not found", "no Host"),
    ("/wrong/abc/", "127.0.0.1:1", 404, b"Not found", "a wrong token"),
    ("/\u00e9/abc/", "127.0.0.1:1", 404, b"Not found", "a token that isn't ASCII"),
    ("/{t}/xyz/", "127.0.0.1:1", 404, b"Not found", "an id never published"),
    ("/{t}/gone/", "127.0.0.1:1", 404, b"Not found", "a doc that can't be read now"),
    ("/{t}/abc/creds.json", "127.0.0.1:1", 404, b"Not found", "nothing but pictures and docs"),
    ("/{t}/abc/../secret.png", "127.0.0.1:1", 404, b"Not found", "nothing outside its directory"),
    ("/{t}/abc/%2e%2e/secret.png", "127.0.0.1:1", 404, b"Not found", "nor encoded"),
    ("/{t}/abc/out.png", "127.0.0.1:1", 404, b"Not found", "nor by a symlink out of it"),
    ("/{t}/abc/.ssh/id.png", "127.0.0.1:1", 404, b"Not found", "nor in a dot directory"),
    ("/{t}/abc/hidden.png", "127.0.0.1:1", 404, b"Not found", "nor by a symlink into one"),
    ("/{t}/abc/img/", "127.0.0.1:1", 404, b"Not found", "no directory listing"),
    ("/{t}/abc//etc/passwd", "127.0.0.1:1", 404, b"Not found", "an absolute path is still under it"),
])
def test_respond(served, path, host, status, body, desc):
    got = served.respond(path.format(t=served.token), host)
    assert (got[0], body in got[2]) == (status, True), desc


def test_a_page_carries_its_csp_nonce(served):
    _, kind, body, nonce = served.respond(f"/{served.token}/abc/", "127.0.0.1:1")
    assert kind.startswith("text/html") and f'nonce="{nonce}"'.encode() in body and nonce


@pytest.mark.parametrize("agrees, desc", [
    (True, "the file here is the one read: a poll stats it, reading nothing"),
    (False, "the read's stamp isn't the file here's (--connect, the daemon's machine's file): a poll reads"),
])
def test_a_stamp_poll_stats_only_a_file_that_agreed(served, tmp_path, agrees, desc):
    st = os.stat(tmp_path / "docs" / "plan.md")
    here = f"{st.st_mtime_ns}:{st.st_size}"
    doc = {"title": "M1", "path": str(tmp_path / "docs" / "plan.md"), "text": "# Plan\n",
           "stamp": here if agrees else "1:9"}
    reads = []
    served.read = lambda key: reads.append(key) or doc
    served.respond(f"/{served.token}/abc/", "127.0.0.1:1")   # the page read
    got = served.respond(f"/{served.token}/abc/?stamp", "127.0.0.1:1")[2]
    assert (got, len(reads)) == ((here.encode(), 1) if agrees else (b"1:9", 2)), desc


def test_one_read_at_a_time_per_doc(served):
    """A poll while the doc is being read (a daemon that hangs) queues no second read: it gets
    the last read, or a 503 (Busy) with none yet."""
    started, release, reads = threading.Event(), threading.Event(), []
    doc = {"title": "M1", "path": "/nowhere/plan.md", "text": "# Plan\n", "stamp": "5:7"}

    def read(key):
        reads.append(key)
        started.set()
        release.wait(5)
        return doc
    served.read = read
    poll = f"/{served.token}/abc/?stamp"
    first = threading.Thread(target=served.respond, args=(poll, "127.0.0.1:1"))
    first.start()
    assert started.wait(5)
    with pytest.raises(mdserve.Busy):
        served.respond(poll, "127.0.0.1:1")
    served.last[("item", "s", "M1")] = doc   # a read before: that, at once
    assert served.respond(poll, "127.0.0.1:1")[:3] == (200, "text/plain", b"5:7")
    release.set()
    first.join(5)
    assert len(reads) == 1, "one read, however many polls"


def test_a_read_that_times_out_starts_no_second_job():
    """A hung daemon: the first read's job never lands, so each poll times out, but only that
    one job is ever started; once it lands, the next read starts a fresh one."""
    started = []
    jobs = mdserve.Jobs(lambda key, landed, failed: started.append((landed, failed)), 0.05)
    for _ in range(3):
        with pytest.raises(TimeoutError):
            jobs.read(("item", "s", "M1"))
    assert len(started) == 1, "one job under way, however many timeouts"
    started[0][0]({"stamp": "5:7"})   # it lands
    with pytest.raises(TimeoutError):   # the next read starts its own, which never lands
        jobs.read(("item", "s", "M1"))
    assert len(started) == 2, "a fresh job once the first landed"


@pytest.mark.parametrize("outcome, wanted, desc", [
    (lambda landed, failed: landed({"stamp": "5:7"}), {"stamp": "5:7"}, "landed: its value"),
    (lambda landed, failed: failed(OSError("daemon")), OSError, "failed: its error raised (a 503)"),
])
def test_a_read_lands_or_fails(outcome, wanted, desc):
    jobs = mdserve.Jobs(lambda key, landed, failed: outcome(landed, failed), 1)
    if wanted is OSError:
        with pytest.raises(OSError):
            jobs.read(("item", "s", "M1"))
    else:
        assert jobs.read(("item", "s", "M1")) == wanted, desc


@pytest.mark.parametrize("platform, on_path, wanted, desc", [
    ("darwin", {"open", "xdg-open"}, ["open"], "macOS: open"),
    ("darwin", set(), ["webbrowser"], "macOS without open: webbrowser"),
    ("win32", {"open", "xdg-open"}, ["startfile"], "Windows: os.startfile"),
    ("linux", {"open", "xdg-open"}, ["open"], "Linux (WSL too): open first"),
    ("linux", {"xdg-open"}, ["xdg-open"], "else xdg-open"),
    ("linux", set(), ["webbrowser"], "else Python's webbrowser"),
])
def test_open_url_picks(monkeypatch, platform, on_path, wanted, desc):
    started = []
    monkeypatch.setattr(mdserve.sys, "platform", platform)
    monkeypatch.setattr(mdserve.shutil, "which", lambda p: f"/bin/{p}" if p in on_path else None)
    monkeypatch.setattr(mdserve.subprocess, "Popen", lambda argv, **kw: started.append(os.path.basename(argv[0])))
    monkeypatch.setattr(mdserve.os, "startfile", lambda url: started.append("startfile"), raising=False)
    monkeypatch.setattr(mdserve.webbrowser, "open", lambda url: started.append("webbrowser") or True)
    assert mdserve.open_url("http://127.0.0.1:1/t/x/")
    assert started == wanted, desc


@pytest.mark.anyio
async def test_alt_shift_b_opens_the_selected_doc_served(monkeypatch, store, sid, doc):
    opened = []
    monkeypatch.setattr(mdserve, "open_url", lambda url: opened.append(url) or True)
    app = WheelhouseApp(store)
    async with app.run_test(size=(160, 40)) as pilot:
        assert not app.check_action("open_in_browser", ()), "no doc shown: the key falls through"
        await select(app, pilot, doc[0])
        await pilot.press("alt+shift+b")
        await pilot.pause()
        assert len(opened) == 1 and opened[0].startswith("http://127.0.0.1:")
        page = await asyncio.to_thread(lambda: urllib.request.urlopen(opened[0], timeout=5).read().decode())
        assert "<h1>The plan</h1>" in page and "<strong>Add as tips.</strong>" in page
        app.items_table.focus()
        await pilot.press("enter")   # full screen: the same key, the same page
        await pilot.pause()
        await pilot.press("alt+shift+b")
        await pilot.pause()
        assert opened[1] == opened[0], "one doc, one URL"
        doc[1].write_text(DOC + "\nMore.\n")
        stamp = await asyncio.to_thread(lambda: urllib.request.urlopen(opened[0] + "?stamp", timeout=5).read())
        assert stamp.decode() not in page, "the file changed: a new stamp, so the page reloads"


@pytest.mark.anyio
async def test_the_footer_offers_browser_while_a_doc_shows(store, sid, doc):
    from claude_wheelhouse.tui import SteadyFooter
    app = WheelhouseApp(store)
    async with app.run_test(size=(160, 40)) as pilot:
        await select(app, pilot, doc[0])
        footer = app.screen.query_one(SteadyFooter)   # built, not just what a build would show
        await until(pilot, lambda: any(k and k[2] == "Browser" for k in footer.shown or ()), "built with Browser")


@pytest.mark.anyio
@pytest.mark.parametrize("fails, said, desc", [
    (lambda url: False, "Couldn't open the browser: http://127.0.0.1:", "nothing opened it"),
    (lambda url: (_ for _ in ()).throw(OSError("no such file")), "Couldn't open the browser (no such file): http://",
     "the program couldn't start"),
])
async def test_a_browser_that_wont_open_says_the_url(monkeypatch, store, sid, doc, fails, said, desc):
    monkeypatch.setattr(mdserve, "open_url", fails)
    app = WheelhouseApp(store)
    async with app.run_test(size=(160, 40)) as pilot:
        await select(app, pilot, doc[0])
        await pilot.press("alt+shift+b")
        await pilot.pause()
        assert any(said in n.message for n in app._notifications), desc
