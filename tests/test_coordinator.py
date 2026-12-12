"""The coordinator session (#413, .plan/coordinator.md): its role, its place in the list, its
own MCP tools, how what it sends is labelled, and that it never owns a PR."""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import Checkbox, DataTable, Input

from claude_wheelhouse import features, host, launch, mcp_server, monitor, ordering, transcript, tui
from claude_wheelhouse.hub import Hub
from claude_wheelhouse.store import COORDINATOR, FROM_COORDINATOR, PRS_SINCE, is_coordinator
from claude_wheelhouse.tui import BLANK, WheelhouseApp

URL = "https://github.com/agentic-utils/claude-wheelhouse/pull/108"


@pytest.fixture
def coord(store, tmp_path):
    return store.create_session(str(tmp_path), name="coord", role=COORDINATOR, runner="sdk")


def as_session(store, sid):
    mcp_server._store, mcp_server._sid = store, sid


# the role

@pytest.mark.parametrize("first, second, refused, desc", [
    (None, None, "", "ordinary sessions, as many as you like"),
    (COORDINATOR, None, "", "an ordinary session beside the coordinator"),
    (None, COORDINATOR, "", "the first coordinator"),
    (COORDINATOR, COORDINATOR, "there is a coordinator already, one", "a second coordinator refused, naming the first"),
    (None, "boss", "role must be coordinator or none", "an unknown role refused"),
])
def test_at_most_one_coordinator(store, tmp_path, first, second, refused, desc):
    one = store.create_session(str(tmp_path), name="one", role=first)
    assert is_coordinator(store.session(one)) == (first == COORDINATOR), desc
    if refused:
        with pytest.raises(ValueError, match=refused):
            store.create_session(str(tmp_path), name="two", role=second)
        assert len(store.sessions()) == 1, desc
    else:
        assert store.session(store.create_session(str(tmp_path), name="two", role=second))["role"] == second, desc


@pytest.mark.parametrize("runner, existing, ok, said, desc", [
    ("sdk", False, True, "", "a coordinator in the wheelhouse"),
    ("tab", False, False, "a coordinator runs in the wheelhouse, not a tab", "never in a tab"),
    ("sdk", True, False, "there is a coordinator already", "a second refused as a Done, not an exception"),
])
def test_hub_new_coordinator(store, tmp_path, monkeypatch, runner, existing, ok, said, desc):
    monkeypatch.setattr(launch, "open_session", lambda *a, **k: None)
    if existing:
        store.create_session(str(tmp_path), name="first", role=COORDINATOR, runner="sdk")
    done = Hub(store, sdk=True).new_session(str(tmp_path), "c", "", "", runner, role=COORDINATOR)
    assert done.ok == ok, desc
    assert said in " ".join(str(n) for n in done.notices), desc
    assert sum(is_coordinator(s) for s in store.sessions()) == (1 if ok or existing else 0), desc


# the session list

@pytest.mark.parametrize("spec, coord_parked, desc", [
    ("", False, "ordering off"),
    ("", True, "ordering off, parked: still the head"),
    ("dot*", False, "under dot*"),
    ("dot*", True, "under dot*, parked, behind running sessions: still the head"),
    ("session", True, "by name, parked, its name last: still the head"),
])
def test_the_coordinator_heads_every_order(store, tmp_path, spec, coord_parked, desc):
    a = store.create_session(str(tmp_path), name="aardvark")
    c = store.create_session(str(tmp_path), name="zz coord", role=COORDINATOR, runner="sdk")
    b = store.create_session(str(tmp_path), name="badger")
    store.set_parked(c, coord_parked)
    rows = store.sessions()
    keyed = {s["id"]: ordering.session_key(spec, s, s["id"] == a, i, s["name"])[0] for i, s in enumerate(rows)}
    assert sorted(keyed, key=keyed.get)[0] == c, desc
    assert set(sorted(keyed, key=keyed.get)[1:]) == {a, b}, desc


@pytest.mark.anyio
@pytest.mark.parametrize("parked, desc", [
    (False, "the coordinator heads the list, bold"),
    (True, "parked, it still heads the list, bold and dimmed, and the Sink still lays the rest"),
])
async def test_the_coordinator_row_is_first_and_bold(store, sid, tmp_path, parked, desc):
    other = store.create_session(str(tmp_path), name="other")
    gone = store.create_session(str(tmp_path), name="gone")
    store.set_parked(gone, True)
    c = store.create_session(str(tmp_path), name="coord", role=COORDINATOR, runner="sdk")
    store.set_parked(c, parked)
    app = WheelhouseApp(store)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        t = app.query_one("#session-list", DataTable)
        keys = [r.key.value for r in t.ordered_rows if not r.key.value.startswith(BLANK)]
        assert keys[0] == c and keys[-1] == gone, f"{desc}: {keys}"
        style = str(t.get_row(c)[1].style)
        assert "bold" in style and ("dim" in style) == parked, f"{desc}: {style}"
        assert "bold" not in str(t.get_row(other)[1].style), desc
        assert c not in t.draggable, desc


@pytest.mark.anyio
async def test_new_session_coordinator_box(store, tmp_path, monkeypatch):
    monkeypatch.setattr(features, "_flag", True)
    launched = []
    monkeypatch.setattr(launch, "open_session", lambda s, i, watch=None, may_tab=True: launched.append(s.session(i)))
    monkeypatch.setenv("WHEELHOUSE_RUNNER", "tab")
    app = WheelhouseApp(store)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("alt+n")
        await pilot.pause()
        app.screen.query_one("#tab", Checkbox).value = True
        app.screen.query_one("#coordinator", Checkbox).value = True
        await pilot.pause()
        assert app.screen.query_one("#cwd", Input).value == str(Path.home()), "it starts in the home directory"
        assert app.screen.query_one("#tab", Checkbox).disabled, "a coordinator never runs in a tab"
        await pilot.click("#launch")
        await pilot.pause()
    assert [(s["role"], s["runner"], s["cwd"]) for s in launched] == [(COORDINATOR, "sdk", str(Path.home()))]


# its tools

CALLS = [
    ("list_sessions", {}),
    ("list_all_items", {}),
    ("read_item", {"session": "demo", "ref": "T1"}),
    ("read_conversation", {"session": "demo"}),
    ("send", {"session": "demo", "text": "hi"}),
    ("flag", {"session": "demo", "ref": "T1", "why": "it blocks a merge"}),
    ("unflag", {"session": "demo", "ref": "T1"}),
    ("tidy", {"session": "demo", "refs": ["T1"], "approval": "Q1"}),
]


@pytest.mark.parametrize("tool, args", CALLS)
def test_coordinator_tools_refuse_any_other_session(store, sid, tool, args):
    as_session(store, sid)
    with pytest.raises(Exception, match=mcp_server.NOT_COORDINATOR):
        getattr(mcp_server, tool)(**args)
    assert store.pending(sid) == [] and store.drafts(sid) == [], f"{tool}: nothing sent"


def test_coordinator_tools_are_the_ones_named():
    assert mcp_server.COORDINATOR_TOOLS == [tool for tool, _ in CALLS]


def test_the_coordinator_reads_the_others(store, sid, coord, tmp_path, monkeypatch):
    as_session(store, coord)
    store.post_item(sid, "task", "build it", "the whole thing")
    store.reply(sid, "T1", "on it", None, by_session=True)
    store.post_item(coord, "task", "its own")
    listed = mcp_server.list_sessions()
    assert listed.startswith(f"demo ({sid[:8]}) [dead]") and "coord (" not in listed, listed
    assert mcp_server.list_all_items() == "demo T1 task [todo] build it"
    assert mcp_server.list_all_items(since="2999-01-01T00:00:00Z").startswith("no open items")
    with pytest.raises(Exception, match="must say its zone"):
        mcp_server.list_all_items(since="2026-01-01T00:00:00")
    assert mcp_server.read_item("demo", "T1").splitlines()[:2] == ["demo T1 task [todo] build it", "the whole thing"]
    assert "claude @ " in mcp_server.read_item(sid[:8], "T1"), "by the start of its id"
    with pytest.raises(Exception, match="no other session named 'coord'"):
        mcp_server.read_item("coord", "T1")
    path = tmp_path / "t.jsonl"
    turns = [{"type": "user", "timestamp": f"2026-12-12T10:0{i}:00Z", "message": {"role": "user", "content": f"ask {i}"}}
             for i in range(3)]
    path.write_text("".join(json.dumps(r) + "\n" for r in turns))
    monkeypatch.setattr(mcp_server.transcript, "locate", lambda s: path)
    text = mcp_server.read_conversation("demo", turns=2)
    assert "ask 0" not in text and "ask 1" in text and "ask 2" in text, text


# what it sends

@pytest.mark.parametrize("mode, parked, sent, drafts, said, desc", [
    ("immediate", False, 1, 0, "sent to demo on T1", "Immediate: sent at once"),
    ("queued", False, 0, 1, "queued for demo on T1", "Queued: into the session's queue, as the person's"),
    ("queued", True, 0, 1, "(parked: sending wakes it)", "parked: queued, and said so"),
])
def test_send_goes_as_the_persons_words_do(store, sid, coord, mode, parked, sent, drafts, said, desc):
    store.post_item(sid, "task", "build it")
    store.set_mode(sid, mode)
    store.set_parked(sid, parked)
    as_session(store, coord)
    assert said in mcp_server.send("demo", "the person says go", ref="T1"), desc
    assert (len(store.pending(sid)), len(store.drafts(sid))) == (sent, drafts), desc
    kinds = {m["kind"] for m in store.db.execute("SELECT kind FROM messages WHERE session_id = ?", (sid,))}
    assert kinds == {FROM_COORDINATOR}, desc


@pytest.mark.parametrize("kinds, expected, desc", [
    ([FROM_COORDINATOR], "[wheelhouse] from coordinator for doug on Q1: m0", "one from the coordinator"),
    ([None], "[wheelhouse] from doug on Q1: m0", "the person's own, as before"),
    ([FROM_COORDINATOR, FROM_COORDINATOR], "[wheelhouse] from coordinator for doug, 2 answers: on Q1: m0 ‖ on Q1: m1",
     "a batch all from the coordinator"),
    ([None, FROM_COORDINATOR], "[wheelhouse] 2 answers: from doug on Q1: m0 ‖ from coordinator for doug on Q1: m1",
     "a mixed batch says whose each is"),
])
def test_monitor_labels_the_coordinators_messages(kinds, expected, desc):
    msgs = [{"id": i, "item_ref": "Q1", "body": f"m{i}", "kind": k} for i, k in enumerate(kinds)]
    assert monitor.format_batch(msgs, person="doug")[0] == expected, desc


@pytest.mark.parametrize("kind, head, desc", [
    (FROM_COORDINATOR, "[wheelhouse] from coordinator for doug on T1:", "a host's turn from the coordinator"),
    (None, "[wheelhouse] from doug on T1:", "the person's own"),
])
def test_host_labels_the_coordinators_messages(kind, head, desc):
    assert host.format_turn([{"item_ref": "T1", "body": "go", "kind": kind}], person="doug") == f"{head}\ngo", desc


# never a PR's owner

def test_post_item_pr_refused_for_the_coordinator(store, coord):
    as_session(store, coord)
    with pytest.raises(Exception, match="a coordinator never owns a PR"):
        mcp_server.post_item("pr", "pins", url=URL)
    assert store.post_pr(coord, URL, "pins", detected=True) is None


def test_the_pr_watcher_skips_the_coordinator(store, coord, tmp_path):
    main = tmp_path / "main.jsonl"
    tool = {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "gh pr create -t x"}}
    done = {"type": "tool_result", "tool_use_id": "a", "content": URL}
    main.write_text("".join(json.dumps({"type": k, "timestamp": "2026-12-12T10:00:00+00:00",
                                        "message": {"role": k, "content": [b]}}) + "\n"
                            for k, b in (("assistant", tool), ("user", done))))
    hub = SimpleNamespace(store=store, pr_watchers={}, pr_activity_at=None)
    store.set_setting(PRS_SINCE, "2000-01-01T00:00:00+00:00")
    Hub.sync_prs(hub, SimpleNamespace(sid=coord, main=main, cutoff=datetime.fromtimestamp(0, timezone.utc), agents={}))
    assert hub.pr_watchers == {} and store.items(coord) == []


# the protocol

@pytest.mark.parametrize("role, runner, has, desc", [
    (COORDINATOR, "sdk", True, "the coordinator is told its part"),
    (None, "sdk", False, "an ordinary hosted session isn't"),
    (None, "tab", False, "nor a tab's"),
])
def test_protocol_for(role, runner, has, desc):
    text = launch.protocol_for({"role": role}, runner)
    assert ("You are the coordinator" in text) == has, desc
    assert "from coordinator for" in text, f"{desc}: every session is told the label carries the person's authority"


# review round 1

def add_item(store, sid, ref, kind, status, title, at, dismissed=None):
    store.db.execute("INSERT INTO items (session_id, ref, kind, title, status, created_at, updated_at, dismissed) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (sid, ref, kind, title, status, at, at, dismissed))


@pytest.mark.parametrize("ref, kind, status, dismissed, listed, desc", [
    ("T1", "task", "running", None, True, "a running task: in the inbox"),
    ("T2", "task", "done", None, False, "a done task: settled"),
    ("T3", "task", "todo", "deleted", False, "deleted by the person"),
    ("T4", "task", "dropped", "dropped", False, "dismissed by the person"),
    ("Q1", "question", "open", None, True, "an open question"),
    ("Q2", "question", "answered", None, False, "an answered question"),
    ("PR1", "pr", "merged", None, False, "a merged PR"),
    ("PR2", "pr", "open", None, True, "an open PR"),
    ("M1", "doc", "read", None, False, "a read doc"),
])
def test_list_all_items_lists_only_the_inbox(store, sid, coord, ref, kind, status, dismissed, listed, desc):
    add_item(store, sid, ref, kind, status, "x", "2026-12-12T10:00:00+00:00", dismissed)
    as_session(store, coord)
    assert (f"demo {ref} " in mcp_server.list_all_items()) == listed, desc


def test_list_all_items_newest_first_and_capped(store, sid, coord, monkeypatch):
    for i in range(3):
        add_item(store, sid, f"T{i}", "task", "todo", f"t{i}", f"2026-12-12T10:0{i}:00+00:00")
    monkeypatch.setattr(mcp_server, "MAX_ITEMS", 2)
    as_session(store, coord)
    assert mcp_server.list_all_items().splitlines() == [
        "demo T2 task [todo] t2", "demo T1 task [todo] t1", "... and 1 older: pass since to see fewer"]


def test_read_conversation_keeps_the_newest_within_its_cap(store, sid, coord, tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps({"type": "user", "timestamp": "2026-12-12T10:00:00Z", "message": {
        "role": "user", "content": f"ask {i} " + "x" * 200}}) + "\n" for i in range(10)))
    monkeypatch.setattr(mcp_server.transcript, "locate", lambda s: path)
    monkeypatch.setattr(mcp_server, "MAX_CONVERSATION", 500)
    as_session(store, coord)
    text = mcp_server.read_conversation("demo", turns=10)
    assert text.startswith("[cut to its last 500 characters") and text.endswith("x" * 50) and "ask 0" not in text
    assert len(text) < 600


@pytest.mark.parametrize("role, runner, desc", [
    (COORDINATOR, "sdk", "the coordinator comes back hosted, SDK mode off or not"),
    (None, "tab", "any other session as new ones run now"),
])
def test_restore_keeps_the_coordinator_hosted(store, tmp_path, monkeypatch, role, runner, desc):
    sid = store.create_session(str(tmp_path), name="c", role=role, runner="sdk")
    monkeypatch.setattr(launch, "open_session", lambda *a, **k: None)
    monkeypatch.setenv("WHEELHOUSE_RUNNER", "tab")
    launch.restore_session(store, sid, sdk=False)
    assert store.session(sid)["runner"] == runner, desc


def test_get_input_and_read_item_say_the_coordinator_sent_it(store, sid, coord, monkeypatch):
    monkeypatch.setattr(mcp_server.getpass, "getuser", lambda: "doug")
    store.post_item(sid, "task", "build it")
    store.send(sid, "go", "T1", kind=FROM_COORDINATOR)
    store.send(sid, "and you", "T1")
    as_session(store, coord)
    assert "coordinator for person @ " in mcp_server.read_item("demo", "T1")
    as_session(store, sid)
    thread = mcp_server.get_input(ref="T1")
    assert "coordinator for person @ " in thread and "\nperson @ " in thread, thread
    store.send(sid, "more", kind=FROM_COORDINATOR)
    assert mcp_server.get_input() == "[general] from coordinator for doug: more"


@pytest.mark.parametrize("kinds, marked, desc", [
    ([FROM_COORDINATOR], [True], "one from the coordinator, as the monitor prints it"),
    ([None], [False], "the person's own, unmarked"),
    ([FROM_COORDINATOR, FROM_COORDINATOR], [True, True], "a batch all from the coordinator"),
    ([None, FROM_COORDINATOR], [False, True], "a mixed batch, each as its sender"),
])
def test_the_conversation_marks_the_coordinators_words(kinds, marked, desc):
    msgs = [{"id": i, "item_ref": None, "body": f"m{i}", "kind": k} for i, k in enumerate(kinds)]
    for text in (monitor.format_batch(msgs, person="doug")[0], host.format_turn(msgs, person="doug")):
        said = transcript.general_text(text)
        assert said == "\n\n".join(transcript.marked(f"m{i}", FROM_COORDINATOR if m else None)
                                   for i, m in enumerate(marked)), f"{desc}: {text!r}"


def test_the_inbox_thread_says_the_coordinator_sent_it(store, sid):
    store.post_item(sid, "task", "build it")
    store.send(sid, "go", "T1", kind=FROM_COORDINATOR)
    store.send(sid, "and you", "T1")
    blocks = tui.thread_blocks((store.item(sid, "T1"), store.thread(sid, "T1")))
    heads = [md.split(" · ")[0] for who, md in blocks if who == "you"]
    assert heads == ["**coordinator for you", "**you"], heads


def test_send_never_answers_a_permission(store, sid, coord):
    add_item(store, sid, "P1", "permission", "open", "Bash: rm -rf build", "2026-12-12T10:00:00+00:00")
    as_session(store, coord)
    with pytest.raises(Exception, match="permission prompts are answered by the person"):
        mcp_server.send("demo", "allow it", ref="P1")
    assert store.pending(sid) == [] and store.drafts(sid) == []
