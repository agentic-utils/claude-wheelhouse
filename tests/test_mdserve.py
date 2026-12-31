"""A doc opened in the browser (#436): mdserve's rendering, its server's refusals, the
opener's choice, and Alt+Shift+B in the app."""

import asyncio
import urllib.request

import pytest

from claude_wheelhouse import mdserve
from claude_wheelhouse.tui import WheelhouseApp
from test_docs_section import DOC, doc, select   # noqa: F401 (doc: the fixture)


@pytest.mark.parametrize("md, wanted, desc", [
    ("| a | b |\n|---|---|\n| 1 | 2 |\n", "<table>", "a table"),
    ("```py\nx = 1\n```\n", '<code class="language-py">', "a fenced block keeps its language"),
    ("- [x] done\n- [ ] to do\n", '<li class="task"><input type="checkbox" disabled checked> done',
     "a task list's ticked box"),
    ("- [ ] to do\n", '<input type="checkbox" disabled> to do', "an unticked box"),
    ("```mermaid\ngraph TD; A-->B\n```\n", '<pre class="mermaid"><code>graph TD; A--&gt;B', "a mermaid fence"),
    ("<script>alert(1)</script>\n", "&lt;script&gt;", "raw HTML shown as text, never run"),
    ("[x](javascript:alert(1))\n", "[x](javascript:alert(1))", "a javascript: link isn't made a link"),
    ("~~gone~~\n", "<s>gone</s>", "strikethrough"),
])
def test_to_html(md, wanted, desc):
    assert wanted in mdserve.to_html(md), desc


@pytest.mark.parametrize("stamp, mermaid, wanted, unwanted, desc", [
    ("1:2", False, ["const stamp = '1:2'", 'fetch("?stamp")'], ["mermaid.esm"], "polls its stamp"),
    (None, False, [], ["?stamp"], "no stamp: no poll"),
    ("1:2", True, ["mermaid.esm", 'nonce="N"'], [], "the mermaid script, with the nonce, only when drawn"),
])
def test_page(stamp, mermaid, wanted, unwanted, desc):
    md = "# T\n\n" + ("```mermaid\ngraph TD; A-->B\n```\n" if mermaid else "")
    out = mdserve.page("<T>", "/d/x.md", md, stamp, "N")
    assert "<title>&lt;T&gt;</title>" in out
    assert all(w in out for w in wanted) and not any(u in out for u in unwanted), desc


@pytest.fixture
def served(tmp_path):
    """A DocServer publishing one doc, docs/plan.md, with a picture, a dotfile and a linked doc
    beside it, and a secret outside its directory; not started (respond is called directly)."""
    docs = tmp_path / "docs"
    (docs / "img").mkdir(parents=True)
    (docs / ".ssh").mkdir()
    (docs / "plan.md").write_text("# Plan\n")
    (docs / "img" / "a.png").write_bytes(b"PNG")
    (docs / ".ssh" / "id").write_text("key")
    (docs / "other.md").write_text("# Other\n")
    (tmp_path / "secret.txt").write_text("secret")
    shown = {"title": "M1 · Plan", "path": str(docs / "plan.md"), "text": "# Plan\n", "stamp": "5:7"}
    server = mdserve.DocServer(lambda key: shown if key == ("item", "s", "M1") else None)
    server.ids[("item", "s", "M1")], server.keys["abc"] = "abc", ("item", "s", "M1")
    server.keys["gone"] = ("item", "s", "M9")
    return server


@pytest.mark.parametrize("path, status, body, desc", [
    ("/{t}/abc/", 200, b"<h1>Plan</h1>", "the doc's page"),
    ("/{t}/abc/?stamp", 200, b"5:7", "its stamp, polled"),
    ("/{t}/abc/img/a.png", 200, b"PNG", "a picture beside it"),
    ("/{t}/abc/other.md", 200, b"<h1>Other</h1>", "a doc it links to, rendered"),
    ("/wrong/abc/", 404, b"Not found", "a wrong token"),
    ("/{t}/xyz/", 404, b"Not found", "an id never published"),
    ("/{t}/gone/", 404, b"Not found", "a doc that can't be read now"),
    ("/{t}/abc/../secret.txt", 404, b"Not found", "nothing outside its directory"),
    ("/{t}/abc/%2e%2e/secret.txt", 404, b"Not found", "nor encoded"),
    ("/{t}/abc/.ssh/id", 404, b"Not found", "nor in a dot directory"),
    ("/{t}/abc/img/", 404, b"Not found", "no directory listing"),
    ("/{t}/abc//etc/passwd", 404, b"Not found", "an absolute path is still under it"),
])
def test_respond(served, path, status, body, desc):
    got = served.respond(path.format(t=served.token))
    assert (got[0], body in got[2]) == (status, True), desc


def test_a_page_carries_its_csp_nonce(served):
    _, kind, body, nonce = served.respond(f"/{served.token}/abc/")
    assert kind.startswith("text/html") and f'nonce="{nonce}"'.encode() in body and nonce


@pytest.mark.parametrize("on_path, wanted, desc", [
    ({"wslview", "explorer.exe"}, "wslview", "wslview first"),
    ({"explorer.exe"}, "explorer.exe", "else Windows' explorer"),
    (set(), "webbrowser", "else Python's webbrowser"),
])
def test_open_url_picks(monkeypatch, on_path, wanted, desc):
    started = []
    monkeypatch.setattr(mdserve.shutil, "which", lambda p: p if p in on_path else None)
    monkeypatch.setattr(mdserve.subprocess, "Popen", lambda argv, **kw: started.append(argv[0]))
    monkeypatch.setattr(mdserve.webbrowser, "open", lambda url: started.append("webbrowser"))
    mdserve.open_url("http://127.0.0.1:1/t/x/")
    assert started == [wanted], desc


@pytest.mark.anyio
async def test_alt_shift_b_opens_the_selected_doc_served(monkeypatch, store, sid, doc):
    opened = []
    monkeypatch.setattr(mdserve, "open_url", opened.append)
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
        await pilot.press("enter")   # full screen: its footer offers Browser, the same page
        await pilot.pause()
        await pilot.press("alt+shift+b")
        await pilot.pause()
        assert opened[1] == opened[0], "one doc, one URL"
        doc[1].write_text(DOC + "\nMore.\n")
        stamp = await asyncio.to_thread(lambda: urllib.request.urlopen(opened[0] + "?stamp", timeout=5).read())
        assert stamp.decode() not in page, "the file changed: a new stamp, so the page reloads"
