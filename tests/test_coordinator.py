"""The coordinator session (#413, .plan/coordinator.md): its role, its place in the list, its
own MCP tools, how what it sends is labelled, and that it never owns a PR."""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import DataTable

from claude_wheelhouse import features, host, hub, launch, mcp_server, models, monitor, ordering, transcript, tui
from claude_wheelhouse.daemon import Daemon, hosts
from claude_wheelhouse.hub import COORDINATOR_RETRY, Hub
from claude_wheelhouse.store import (COORDINATOR, COORDINATOR_NAME, FROM_COORDINATOR, PROTOCOL_VERSION, PRS_SINCE,
                                     Store,
                                     is_coordinator)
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
    (COORDINATOR, COORDINATOR, "there is a coordinator already, Coordinator", "a second coordinator refused, naming the first"),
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
async def test_new_session_has_no_coordinator_box(store, monkeypatch):
    """The coordinator starts by itself (#420): New session offers no box for one, in SDK mode too."""
    monkeypatch.setattr(features, "_flag", True)
    app = WheelhouseApp(store)
    async with app.run_test(size=(180, 40)) as pilot:
        await pilot.press("alt+n")
        await pilot.pause()
        assert app.screen.query("#tab"), "the dialog is open, in SDK mode"
        assert not app.screen.query("#coordinator")


# its name (#420)

def test_coordinator_named_coordinator(store, tmp_path, db_file):
    c = store.create_session(str(tmp_path), name="doug", role=COORDINATOR, runner="sdk")
    other = store.create_session(str(tmp_path), name="doug")
    assert [store.session(s)["name"] for s in (c, other)] == [COORDINATOR_NAME, "doug"], "named Coordinator, whatever typed"
    with store.tx() as db:   # one made before #420
        db.execute("UPDATE sessions SET name = 'doug' WHERE id = ?", (c,))
    assert [Store(db_file).session(s)["name"] for s in (c, other)] == [COORDINATOR_NAME, "doug"], "renamed on open"
    done = Hub(store, sdk=True).rename(c, "boss")
    assert not done.ok and "always named Coordinator" in done.notices[0].text, "never renamed"
    assert store.session(c)["name"] == COORDINATOR_NAME


# started by itself (#420)

@pytest.mark.parametrize("sdk, existing, started, desc", [
    (True, None, True, "SDK mode, none: one started"),
    (False, None, False, "SDK mode off: never"),
    (True, "running", False, "one there already"),
    (True, "parked", False, "one parked: left to Unpark, not a second"),
])
def test_keep_coordinator(store, tmp_path, monkeypatch, sdk, existing, started, desc):
    launched = []
    monkeypatch.setattr(launch, "open_session", lambda s, i, may_tab=True: launched.append(s.session(i)))
    if existing:
        c = store.create_session(str(tmp_path), role=COORDINATOR, runner="sdk")
        store.set_parked(c, existing == "parked")
    hub = Hub(store, sdk=sdk)
    hub.keep_coordinator()
    hub.keep_coordinator()   # again, as the next tick: never a second
    assert sum(is_coordinator(s) for s in store.sessions()) == (1 if started or existing else 0), desc
    if started:
        s, = launched
        model, effort = models.chosen(None, None)
        assert (s["name"], s["role"], s["runner"], s["cwd"], s["brief"], s["model"], s["effort"]) == \
            (COORDINATOR_NAME, COORDINATOR, "sdk", str(Path.home()), "", model, effort), desc
    else:
        assert launched == [], desc


def test_keep_coordinator_failed_waits(store, monkeypatch, capsys):
    """A start that fails is logged, and not tried again for COORDINATOR_RETRY seconds."""
    tries = []
    def refuse(*a, **k):
        tries.append(1)
        raise ValueError("the disk is full")
    monkeypatch.setattr(store, "create_session", refuse)
    hub = Hub(store, sdk=True)
    for at in (0, 10, COORDINATOR_RETRY - 1, COORDINATOR_RETRY):
        hub.keep_coordinator(at=at)
    assert len(tries) == 2, "tried at 0, then not until the wait is over"
    assert "couldn't start the coordinator (the disk is full)" in capsys.readouterr().err


@pytest.mark.parametrize("coordinate, desc", [(True, "the daemon main runs"), (False, "a test's daemon")])
def test_daemon_tick_starts_coordinator(store, monkeypatch, coordinate, desc):
    monkeypatch.setattr(launch, "open_session", lambda *a, **k: None)
    d = Daemon(store, hosts("127.0.0.1", 7428), "token", inline=True, sdk=True, coordinate=coordinate)
    d.tick()
    assert [s["name"] for s in store.sessions() if is_coordinator(s)] == ([COORDINATOR_NAME] if coordinate else []), desc


# its tools

CALLS = [
    ("list_sessions", {}),
    ("list_all_items", {}),
    ("read_item", {"session": "demo", "ref": "T1"}),
    ("read_conversation", {"session": "demo"}),
    ("send", {"session": "demo", "text": "hi"}),
    ("send_queue", {"session": "demo"}),
    ("close_session", {"sessions": ["demo"], "asked": 1}),
    ("park_sessions", {"sessions": ["demo"], "asked": 1}),
    ("create_session", {"name": "gws", "directory": "/tmp", "brief": "look into it", "asked": 1}),
    ("unpark_sessions", {"sessions": ["demo"], "asked": 1}),
    ("relaunch_sessions", {"sessions": ["demo"], "asked": 1}),
    ("compact_session", {"session": "demo", "asked": 1}),
    ("interrupt_session", {"session": "demo", "asked": 1}),
    ("rename_session", {"session": "demo", "name": "gws", "asked": 1}),
    ("set_send_mode", {"session": "demo", "mode": "queued", "asked": 1}),
    ("set_model", {"session": "demo", "model": "claude-opus-5-5", "asked": 1}),
    ("set_effort", {"session": "demo", "effort": "high", "asked": 1}),
    ("fork_session", {"session": "demo", "name": "gws", "asked": 1}),
    ("reconnect_mcp", {"session": "demo", "server": "github", "asked": 1}),
    ("answer_permission", {"session": "demo", "ref": "P1", "decision": "allow", "asked": 1}),
    ("flag", {"session": "demo", "ref": "T1", "why": "it blocks a merge"}),
    ("unflag", {"session": "demo", "ref": "T1"}),
    ("tidy", {"items": {"demo": ["T1"]}, "approval": "Q1"}),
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

@pytest.mark.parametrize("mode, parked, now, sent, drafts, said, desc", [
    ("immediate", False, True, 1, 0, "sent to demo on T1", "Immediate: sent at once"),
    ("queued", False, True, 1, 0, "sent to demo on T1", "Queued: sent at once all the same (#416)"),
    ("queued", True, True, 1, 0, "which is parked: it reads it once it runs again", "parked: sent, and said so"),
    ("immediate", False, False, 1, 0, "sent to demo on T1", "now=false, Immediate: sent at once"),
    ("queued", False, False, 0, 1, "queued for demo on T1", "now=false, Queued: into the session's queue"),
    ("queued", True, False, 0, 1, "(parked: sending wakes it)", "now=false, parked: queued, and said so"),
])
def test_send_goes_at_once_unless_told_to_queue(store, sid, coord, mode, parked, now, sent, drafts, said, desc):
    store.post_item(sid, "task", "build it")
    store.set_mode(sid, mode)
    store.set_parked(sid, parked)
    as_session(store, coord)
    assert said in mcp_server.send("demo", "the person says go", ref="T1", now=now), desc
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


@pytest.mark.parametrize("kind, ids, head, desc", [
    (None, True, "[wheelhouse] from doug (general) (message 7):", "the coordinator sees the person's message ids"),
    (FROM_COORDINATOR, True, "[wheelhouse] from coordinator for doug (general):", "never on a relay"),
    (None, False, "[wheelhouse] from doug (general):", "any other session sees none"),
])
def test_host_shows_the_coordinator_message_ids(kind, ids, head, desc):
    msgs = [{"id": 7, "item_ref": None, "body": "close them", "kind": kind}]
    assert host.format_turn(msgs, person="doug", ids=ids) == f"{head}\nclose them", desc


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
    for text in (monitor.format_batch(msgs, person="doug")[0], host.format_turn(msgs, person="doug"),
                 host.format_turn(msgs, person="doug", ids=True)):   # the coordinator's host: ids (#429)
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
    with pytest.raises(Exception, match="never answered by a message: .* call answer_permission"):
        mcp_server.send("demo", "allow it", ref="P1")
    assert store.pending(sid) == [] and store.drafts(sid) == []


# sending a queue and closing sessions (#416)

@pytest.mark.parametrize("status, drafts, op, said, left, desc", [
    ("live", 2, None, "sent 2 to demo", 0, "running: the whole queue goes"),
    ("live", 0, None, "nothing queued for that session", 0, "nothing queued: said so"),
    ("dead", 1, None, "demo isn't running: Relaunch it first", 1, "not running: it stays queued"),
    ("live", 1, "park", "demo is busy", 1, "busy: refused, it stays queued"),
])
def test_send_queue_sends_as_the_send_button_does(store, sid, coord, monkeypatch, status, drafts, op, said, left, desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    for i in range(drafts):   # the person's own draft, then the coordinator's queued relays
        store.queue(sid, f"draft {i}", kind=FROM_COORDINATOR if i else None)
    if op:
        store.request(sid, op)
    as_session(store, coord)
    assert said in mcp_server.send_queue("demo"), desc
    assert len(store.drafts(sid)) == left, desc


def said_by_person(store, sid, text="close demo", kind=None) -> int:
    store.send(sid, text, kind=kind)
    return store.db.execute("SELECT max(id) FROM messages WHERE session_id = ?", (sid,)).fetchone()[0]


@pytest.mark.parametrize("status, parked, op, said, gone, asked_to_end, desc", [
    ("live", False, None, "demo: asked to stop & forget", False, True, "running: asked, so it runs its own steps"),
    ("dead", False, None, "demo: forgotten (dead: nothing to stop)", True, False, "dead: forgotten at once"),
    ("dead", True, None, "demo: forgotten (parked: nothing to stop)", True, False, "parked: forgotten at once"),
    ("live", False, "park", "demo: demo is busy", False, False, "running and busy: refused"),
    ("dead", False, "park", "demo: demo is busy", False, False, "not running and busy: refused"),
    ("live", False, "end", "demo: already asked to stop & forget", False, True, "asked already: said so"),
])
def test_close_session_does_what_stop_and_forget_does(store, sid, coord, monkeypatch, status, parked, op, said,
                                                       gone, asked_to_end, desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    stopped = []   # Stop & Forget's forced path: its stop is guarded, a no-op on a process gone
    monkeypatch.setattr(Hub, "stop_process", staticmethod(lambda s: stopped.append(s["id"]) or False))
    store.set_parked(sid, parked)
    if op:
        store.request(sid, op)
    asked = said_by_person(store, coord)
    as_session(store, coord)
    assert mcp_server.close_session(["demo"], asked).startswith(said), desc
    assert stopped == ([sid] if gone else []), f"{desc}: stopped only on the forced path"
    row = store.session(sid)
    assert (row is None) == gone, desc
    assert gone or bool(row["end_requested_at"]) == asked_to_end, desc


@pytest.mark.parametrize("whose, kind, refused, desc", [
    ("coord", FROM_COORDINATOR, "isn't one", "not the person's own words"),
    ("demo", None, "isn't one", "a message in another session"),
    ("coord", "draft", "isn't one", "a draft, never sent"),
    ("coord", None, "", "the person's own message to the coordinator"),
])
def test_close_session_needs_the_persons_own_ask(store, sid, coord, monkeypatch, whose, kind, refused, desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "dead")
    where = coord if whose == "coord" else sid
    if kind == "draft":
        store.queue(where, "close demo")
        asked = store.drafts(where)[0]["id"]
    else:
        asked = said_by_person(store, where, kind=kind)
    as_session(store, coord)
    if refused:
        with pytest.raises(Exception, match=refused):
            mcp_server.close_session(["demo"], asked)
        assert store.session(sid) is not None, desc
    else:
        assert "forgotten" in mcp_server.close_session(["demo"], asked), desc


def test_close_session_takes_several_and_never_itself(store, sid, coord, tmp_path, monkeypatch):
    other = store.create_session(str(tmp_path), name="other")
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "live" if s["id"] == other else "dead")
    asked = said_by_person(store, coord)
    as_session(store, coord)
    for me in (COORDINATOR_NAME, coord, coord[:8]):
        with pytest.raises(Exception, match="you can't close yourself"):
            mcp_server.close_session(["demo", me], asked)
    with pytest.raises(Exception, match="no other session named 'nobody'"):
        mcp_server.close_session(["demo", "nobody"], asked)
    assert store.session(sid) is not None, "a bad name closes nothing"
    said = mcp_server.close_session(["demo", "other", sid], asked)
    assert said.splitlines() == ["demo: forgotten (dead: nothing to stop)", "other: asked to stop & forget"], said


@pytest.mark.parametrize("status, how, parked, op, compact, said, forced, asked_to_park, desc", [
    ("live", "tab", False, None, False, "demo: asked to park", False, True, "running: asked, so it runs its own steps"),
    ("live", "sdk", False, None, True, "demo: asked to park, then compact", False, True, "hosted: compact once parked"),
    ("live", "tab", False, None, True, "demo: runs in a terminal tab, where compaction isn't offered", False, False,
     "a tab: compact refused, as Park's"),
    ("dead", "tab", False, None, False, "demo: parked (dead: nothing to stop)", True, False, "dead: parked at once"),
    ("dead", "tab", True, None, False, "demo: parked already", False, False, "parked already: left"),
    ("live", "tab", False, "park", False, "demo: already asked to park", False, True, "asked already: said so"),
    ("live", "tab", False, "end", False, "demo: demo is busy", False, False, "running and busy: refused"),
    ("dead", "tab", False, "end", False, "demo: demo is busy", False, False, "not running and busy: refused"),
])
def test_park_sessions_does_what_park_does(store, sid, coord, monkeypatch, status, how, parked, op, compact, said,
                                           forced, asked_to_park, desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    stopped = []   # Park's forced path: its stop is guarded, a no-op on a process gone
    monkeypatch.setattr(Hub, "stop_process", staticmethod(lambda s: stopped.append(s["id"]) or False))
    store.set_runner(sid, how)
    store.set_parked(sid, parked)
    if op:
        store.request(sid, op)
    asked = said_by_person(store, coord, "park demo")
    as_session(store, coord)
    assert mcp_server.park_sessions(["demo"], asked, compact).startswith(said), desc
    assert stopped == ([sid] if forced else []), f"{desc}: stopped only on the forced path"
    row = store.session(sid)
    assert bool(row["parked"]) == (parked or forced), desc
    assert bool(row["park_requested_at"]) == asked_to_park, desc
    assert bool(row["park_compact"]) == (asked_to_park and compact), desc


def test_park_sessions_needs_the_persons_ask_and_never_itself(store, sid, coord, tmp_path, monkeypatch):
    other = store.create_session(str(tmp_path), name="other")
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "live" if s["id"] == other else "dead")
    as_session(store, coord)
    with pytest.raises(Exception, match="asking for this park; .* isn't one"):
        mcp_server.park_sessions(["demo"], said_by_person(store, coord, kind=FROM_COORDINATOR))
    asked = said_by_person(store, coord, "park demo and other")
    for me in (COORDINATOR_NAME, coord, coord[:8]):
        with pytest.raises(Exception, match="you can't park yourself"):
            mcp_server.park_sessions(["demo", me], asked)
    with pytest.raises(Exception, match="no other session named 'nobody'"):
        mcp_server.park_sessions(["demo", "nobody"], asked)
    assert not store.session(sid)["parked"], "a bad name parks nothing"
    said = mcp_server.park_sessions(["demo", "other", sid], asked)
    assert said.splitlines() == ["demo: parked (dead: nothing to stop)", "other: asked to park"], said


# answering other sessions' permission prompts (#423)

@pytest.mark.parametrize("ref, decision, asked, message, refused, said, desc", [
    ("P1", "allow", "none", "", True, "isn't one", "asked names no message"),
    ("P1", "allow", "demo", "", True, "isn't one", "asked is a message in another session"),
    ("P1", "allow", "relay", "", True, "isn't one", "asked is the coordinator's own relay, not the person's words"),
    ("P1", "allow", "cancel", "", True, "isn't one", "asked is the wheelhouse's own cancel message, not the person's"),
    ("P1", "allow", "early", "", True, "written before demo raised P1", "asked is older than the prompt"),
    ("P1", "allow", "same", "", True, "written before demo raised P1", "asked shares the prompt's second"),
    ("P1", "allow", "output", "", True, "isn't one", "asked is a run's output, sent as the person's (#257)"),
    ("P1", "maybe", "coord", "", True, "decision must be allow, always or deny", "a decision there isn't"),
    ("T1", "allow", "coord", "", True, "demo T1 is a task, not a permission prompt", "not a permission"),
    ("P9", "allow", "coord", "", True, "no item P9 in demo", "no such item"),
    ("P2", "allow", "coord", "", True, r"demo P2 was answered already \(denied\): close your question", "already answered"),
    ("P1", "always", "coord", "", True, "offered no rule to keep for demo P1", "always, with no rule offered"),
    ("P1", "allow", "coord", "", False, "demo P1: allowed", "allow"),
    ("P3", "always", "coord", "", False, "demo P3: allowed, and its rule kept", "always, with a rule offered"),
    ("P1", "deny", "coord", " use rg ", False, "demo P1: denied", "deny, with the person's reason"),
])
def test_answer_permission(store, sid, coord, ref, decision, asked, message, refused, said, desc):
    store.post_item(sid, "task", "build it")
    store.post_permission(sid, "Bash: rm -rf build", "body")
    store.post_permission(sid, "Bash: ls", "body")
    store.answer_permission(sid, "P2", "deny", "no")
    store.post_permission(sid, "Bash: make", "body", offers_rule=True)
    ids = {"none": 9999, "demo": said_by_person(store, sid, "allow it"),
           "relay": said_by_person(store, coord, "allow it", kind=FROM_COORDINATOR),
           "early": said_by_person(store, coord, "go"),
           "same": said_by_person(store, coord, "go"),
           "coord": said_by_person(store, coord, "allow it")}
    store.db.execute("UPDATE messages SET created_at = '2026-01-01T00:00:00+00:00' WHERE id = ?", (ids["early"],))
    store.db.execute("UPDATE messages SET created_at = (SELECT created_at FROM items WHERE session_id = ? AND ref = 'P1') "
                     "WHERE id = ?", (sid, ids["same"]))
    store.db.execute("UPDATE messages SET created_at = '2027-01-01T00:00:00+00:00' WHERE id = ?", (ids["coord"],))
    cmd, _ = store.post_command(coord, "echo allow", "to check the shell", want_output=True)
    hub.send_or_queue(store, coord, cmd, "allow", now=True)   # what quickshell sends once it has run
    ids["output"] = store.db.execute("SELECT max(id) FROM messages WHERE session_id = ?", (coord,)).fetchone()[0]
    store.db.execute("UPDATE messages SET created_at = '2027-01-01T00:00:00+00:00' WHERE id = ?", (ids["output"],))
    store.request(coord, "park")   # told, then cancelled: the wheelhouse's cancel message (store.say_cancelled)
    store.db.execute("UPDATE sessions SET park_told_at = created_at WHERE id = ?", (coord,))
    store.cancel_request(coord, "park")
    ids["cancel"] = store.db.execute("SELECT max(id) FROM messages WHERE session_id = ?", (coord,)).fetchone()[0]
    assert "cancelled the park request" in store.db.execute("SELECT body FROM messages WHERE id = ?",
                                                           (ids["cancel"],)).fetchone()[0]
    before = {r["ref"]: (r["status"], r["answer"]) for r in store.items(sid)}
    as_session(store, coord)
    if refused:
        with pytest.raises(Exception, match=said):
            mcp_server.answer_permission("demo", ref, decision, ids[asked], message)
        assert {r["ref"]: (r["status"], r["answer"]) for r in store.items(sid)} == before, f"{desc}: nothing answered"
        return
    assert mcp_server.answer_permission("demo", ref, decision, ids[asked], message) == said, desc
    item = store.item(sid, ref)
    assert (item["status"], json.loads(item["answer"])) == (
        "denied" if decision == "deny" else "allowed",
        {"decision": decision, "message": message.strip(), "by": COORDINATOR}), desc


def test_answer_permission_never_its_own(store, sid, coord):
    store.post_permission(coord, "Bash: ls", "body")
    asked = said_by_person(store, coord, "allow it")
    as_session(store, coord)
    with pytest.raises(Exception, match="no other session named 'coord'"):
        mcp_server.answer_permission("coord", "P1", "allow", asked)
    assert store.item(coord, "P1")["status"] == "open", "its own prompts are the person's to answer"


# starting and unparking sessions (#428)


@pytest.fixture
def launched(monkeypatch, sdk_on):
    """Every launch a test asks for, as the session's row then: nothing real starts. SDK mode
    on, as the coordinator's host passes it on."""
    rows = []
    monkeypatch.setattr(launch, "open_session", lambda s, i, may_tab=True: rows.append(s.session(i)))
    return rows


@pytest.mark.parametrize("args, whose, kind, refused, desc", [
    ({"name": "Coordinator"}, "coord", None, "the coordinator's own name", "the coordinator's name"),
    ({"name": " coordinator "}, "coord", None, "the coordinator's own name", "its name in any case"),
    ({"name": "DEMO"}, "coord", None, "a session named 'DEMO' already", "a name another session has, in any case"),
    ({"name": "  "}, "coord", None, "name must say", "no name"),
    ({"directory": "proj"}, "coord", None, "must be an absolute path", "a relative directory"),
    ({"directory": "~/nowhere"}, "coord", None, "no such directory", "a directory that doesn't exist"),
    ({"brief": "  "}, "coord", None, "brief must give", "an empty brief"),
    ({"model": "gpt-9"}, "coord", None, "model must be one of", "a model models.py doesn't know"),
    ({"effort": "huge"}, "coord", None, "effort must be one of", "an effort models.py doesn't know"),
    ({}, "coord", FROM_COORDINATOR, "isn't one", "not the person's own words"),
    ({}, "demo", None, "isn't one", "a message in another session"),
    ({}, "coord", "sdk off", "a new session runs in a tab", "SDK mode off, as the host passed it on"),
])
def test_create_session_refuses(store, sid, coord, tmp_path, monkeypatch, launched, args, whose, kind, refused,
                                desc):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "proj").mkdir()
    if kind == "sdk off":
        monkeypatch.setattr(features, "_flag", False)
        kind = None
    asked = said_by_person(store, coord if whose == "coord" else sid, "spin me up a session", kind=kind)
    as_session(store, coord)
    call = {"name": "gws", "directory": "~/proj", "brief": "look into it", "asked": asked, **args}
    with pytest.raises(Exception, match=refused):
        mcp_server.create_session(**call)
    assert len(store.sessions()) == 2 and launched == [], f"{desc}: nothing made or launched"


@pytest.mark.parametrize("directory, model, effort, fails, desc", [
    ("~/proj", "", "", False, "~ expanded, the defaults"),
    ("{tmp}/proj/", "claude-opus-5-5", "xhigh", False, "an absolute path, the model and effort asked for"),
    ("~/proj", "", "", True, "made, but its launch failed"),
])
def test_create_session_starts_one_hosted(store, coord, tmp_path, monkeypatch, launched, directory, model, effort,
                                          fails, desc):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "proj").mkdir()
    if fails:
        monkeypatch.setattr(launch, "open_session", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no claude")))
    asked = said_by_person(store, coord, "spin me up a session")
    as_session(store, coord)
    said = mcp_server.create_session(" gws  routing ", directory.format(tmp=tmp_path), " look into it ", asked,
                                     model, effort)
    s = next(r for r in store.sessions() if r["id"] != coord)
    where = f"gws routing ({s['id'][:8]}) in {tmp_path / 'proj'}"
    head = f"made {where}, but it didn't start: no claude" if fails else f"started {where}"
    assert said == f"{head}\nits brief, as sent:\nlook into it", f"{desc}: the brief verbatim, to show the person"
    assert (s["name"], s["cwd"], s["brief"], s["runner"], s["role"]) == (
        "gws routing", str(tmp_path / "proj"), "look into it", "sdk", None), desc
    assert (s["model"], s["effort"]) == models.chosen(model or None, effort or None), desc
    assert [r["id"] for r in launched] == ([] if fails else [s["id"]]), desc
    with pytest.raises(Exception, match="a session named 'Gws Routing' already"):
        mcp_server.create_session("Gws Routing", directory.format(tmp=tmp_path), "look into it", asked)
    assert len(store.sessions()) == 2, f"{desc}: a retry makes no second session"


@pytest.mark.parametrize("status, parked, op, tab, said, launches, parked_after, desc", [
    ("dead", True, None, False, "demo: unparked, starting again", True, False, "parked: comes back hosted"),
    ("live", True, None, False, "demo: unparked (it was running)", False, False, "parked but running: marked only"),
    ("dead", False, None, False, "demo: not parked (dead)", False, False, "not parked: left"),
    ("dead", True, "end", False, "demo: demo is busy", False, True, "not running and busy: refused"),
    ("live", True, "end", False, "demo: demo is busy", False, True, "running and busy: refused"),
    ("dead", True, None, True, "demo: demo would come back in a terminal tab", False, True,
     "tabs the default: never a tab, the person unparks it"),
])
def test_unpark_sessions_does_what_unpark_does(store, sid, coord, monkeypatch, launched, status, parked, op, tab,
                                               said, launches, parked_after, desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    if tab:
        monkeypatch.setenv("WHEELHOUSE_RUNNER", "tab")
    else:
        monkeypatch.delenv("WHEELHOUSE_RUNNER", raising=False)
    store.set_parked(sid, parked)
    if op:
        store.request(sid, op)
    asked = said_by_person(store, coord, "unpark demo")
    as_session(store, coord)
    assert mcp_server.unpark_sessions(["demo"], asked).startswith(said), desc
    assert [(r["id"], r["runner"]) for r in launched] == ([(sid, "sdk")] if launches else []), desc
    assert bool(store.session(sid)["parked"]) == parked_after, desc


def test_unpark_sessions_needs_the_persons_ask_and_never_itself(store, sid, coord, tmp_path, monkeypatch, launched):
    monkeypatch.delenv("WHEELHOUSE_RUNNER")   # conftest's tab: hosted, as SDK mode's default
    other = store.create_session(str(tmp_path), name="other")
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "dead")
    store.set_parked(sid, True)
    store.set_parked(other, True)
    as_session(store, coord)
    with pytest.raises(Exception, match="asking for this unpark; .* isn't one"):
        mcp_server.unpark_sessions(["demo"], said_by_person(store, coord, kind=FROM_COORDINATOR))
    asked = said_by_person(store, coord, "unpark demo and other")
    for me in (COORDINATOR_NAME, coord, coord[:8]):
        with pytest.raises(Exception, match="you can't unpark yourself"):
            mcp_server.unpark_sessions(["demo", me], asked)
    with pytest.raises(Exception, match="no other session named 'nobody'"):
        mcp_server.unpark_sessions(["demo", "nobody"], asked)
    assert launched == [] and store.session(sid)["parked"], "a bad name unparks nothing"
    said = mcp_server.unpark_sessions(["demo", "other", sid], asked)
    assert said.splitlines() == ["demo: unparked, starting again", "other: unparked, starting again"], said


# the person's other controls on a session (#428, stage 2)

CONTROLS = [   # each control, its other arguments, and the word its ask is checked for
    ("relaunch_sessions", {"sessions": ["{s}"]}, "relaunch"),
    ("compact_session", {"session": "{s}"}, "compaction"),
    ("interrupt_session", {"session": "{s}"}, "interrupt"),
    ("rename_session", {"session": "{s}", "name": "gws"}, "rename"),
    ("set_send_mode", {"session": "{s}", "mode": "queued"}, "send mode"),
    ("set_model", {"session": "{s}", "model": "claude-opus-5-5"}, "model change"),
    ("set_effort", {"session": "{s}", "effort": "high"}, "effort change"),
    ("fork_session", {"session": "{s}", "name": "gws"}, "fork"),
    ("reconnect_mcp", {"session": "{s}", "server": "github"}, "reconnect"),
]


def call(tool, args, target, asked):
    filled = {k: [x.format(s=target) for x in v] if isinstance(v, list) else v.format(s=target)
              for k, v in args.items()}
    return getattr(mcp_server, tool)(**filled, asked=asked)


@pytest.mark.parametrize("tool, args, noun", CONTROLS)
def test_controls_need_the_persons_ask_and_never_itself(store, sid, coord, monkeypatch, launched, tool, args, noun):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "live")
    as_session(store, coord)
    before = dict(store.session(sid))
    with pytest.raises(Exception, match=f"asking for this {noun}; .* isn't one"):
        call(tool, args, "demo", said_by_person(store, coord, kind=FROM_COORDINATOR))
    with pytest.raises(Exception, match=f"asking for this {noun}; .* isn't one"):
        call(tool, args, "demo", said_by_person(store, sid))
    asked = said_by_person(store, coord, "do it")
    for me in (COORDINATOR_NAME, coord, coord[:8]):
        with pytest.raises(Exception, match="you can't .* yourself: the person does that for the coordinator"):
            call(tool, args, me, asked)
    with pytest.raises(Exception, match="no other session named 'nobody'"):
        call(tool, args, "nobody", asked)
    after = dict(store.session(sid))
    assert {k: v for k, v in after.items() if before[k] != v} == {}, f"{tool}: nothing changed"
    assert len(store.sessions()) == 2 and launched == [], f"{tool}: nothing made or launched"


def hosted(store, sid, activity="idle", code=None, how="sdk"):
    """sid as a host's session that has said its activity, on code at code (this store's by default)."""
    store.set_runner(sid, how)
    with store.tx() as db:
        db.execute("UPDATE sessions SET activity = ?, code_version = ? WHERE id = ?",
                   (activity, PROTOCOL_VERSION if code is None else code, sid))


BIG = hub.COMPACT_FIRST_TOKENS + 50_000


@pytest.mark.parametrize("tokens, compact_first, said, stopped, compacting, desc", [
    (BIG, None, f"demo: its context is {BIG // 1000}k tokens", False, False,
     "a large context: refused, the person chooses, as Relaunch's dialog asks"),
    (BIG, True, "demo: compacting first (it's asked what to keep), then relaunching", False, True,
     "the person chose compact first"),
    (BIG, False, "demo: stopping its host, then starting it again", True, False, "the person chose relaunch now"),
    (1000, None, "demo: stopping its host, then starting it again", True, False, "a small context: nothing to ask"),
    (BIG, "sdk off", "demo: compacting first isn't offered with SDK mode off", False, False,
     "SDK mode off: Relaunch never offers compact first"),
])
def test_relaunch_sessions_asks_compact_first_as_relaunch_does(store, sid, coord, monkeypatch, launched, tokens,
                                                               compact_first, said, stopped, compacting, desc):
    if compact_first == "sdk off":
        monkeypatch.setattr(features, "_flag", False)
        compact_first = True
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "live")
    monkeypatch.setattr(hub.liveness, "is_alive", lambda *a: True)
    stops = []
    monkeypatch.setattr(Hub, "stop_process", staticmethod(lambda s: stops.append(s["id"]) or True))
    hosted(store, sid)
    with store.tx() as db:
        db.execute("UPDATE sessions SET context_tokens = ? WHERE id = ?", (tokens, sid))
    asked = said_by_person(store, coord, "relaunch demo")
    as_session(store, coord)
    assert mcp_server.relaunch_sessions(["demo"], asked, compact_first).startswith(said), desc
    assert stops == ([sid] if stopped else []), desc
    row = store.session(sid)
    assert (row["host_command"] == "compact") == compacting, desc
    stored = store.relaunches().get(sid)
    assert (stored is not None and stored[2] is not None) == compacting, f"{desc}: a compacting relaunch recorded"
    assert (stored is not None) == (stopped or compacting), desc


@pytest.mark.parametrize("status, how, activity, parked, op, said, launches, stopped, desc", [
    ("dead", "sdk", "idle", False, None, "demo: starting again", True, False, "not running: comes back hosted"),
    ("dead", "sdk", "idle", True, None, "demo: unparked, starting again", True, False, "parked: unparked, as Relaunch"),
    ("live", "sdk", "idle", False, None, "demo: stopping its host, then starting it again", False, True,
     "a running host: stopped, for the daemon to start again"),
    ("live", "sdk", "writing", False, None, "demo: mid-turn, and relaunching now loses that turn", False, False,
     "mid-turn: refused, the person decides"),
    ("live", "tab", "idle", False, None, "demo: runs in a terminal tab: the person relaunches it", False, False,
     "a tab: never relaunched into one"),
    ("starting", "sdk", "idle", False, None, "demo: still starting", False, False, "starting: as the button says"),
    ("live", "sdk", "idle", False, "relaunch", "demo: already relaunching", False, False, "a relaunch under way"),
    ("dead", "sdk", "idle", False, "end", "demo is busy", False, False, "busy: refused"),
])
def test_relaunch_sessions_does_what_relaunch_does(store, sid, coord, monkeypatch, launched, status, how, activity,
                                                   parked, op, said, launches, stopped, desc):
    monkeypatch.delenv("WHEELHOUSE_RUNNER")   # conftest's tab: hosted, as SDK mode's default
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    monkeypatch.setattr(hub.liveness, "is_alive", lambda *a: status != "dead")
    stops = []
    monkeypatch.setattr(Hub, "stop_process", staticmethod(lambda s: stops.append(s["id"]) or True))
    hosted(store, sid, activity, how=how)
    store.set_parked(sid, parked)
    if op == "relaunch":
        store.set_relaunch(sid, (1, 2), 9e9)
    elif op:
        store.request(sid, op)
    asked = said_by_person(store, coord, "relaunch demo")
    as_session(store, coord)
    assert mcp_server.relaunch_sessions(["demo"], asked).startswith(said), desc
    assert [r["id"] for r in launched] == ([sid] if launches else []), desc
    assert stops == ([sid] if stopped else []), desc
    if stopped:
        assert store.relaunch_origin(sid) == COORDINATOR, f"{desc}: recorded for the daemon's hub"


@pytest.mark.parametrize("origin, adopted, desc", [
    (COORDINATOR, True, "the coordinator's: the daemon's hub starts it again once its host has gone"),
    ("person", False, "another wheelhouse's own: left to it, as before"),
])
def test_the_hub_finishes_the_coordinators_relaunch(store, sid, coord, monkeypatch, launched, origin, adopted, desc):
    monkeypatch.delenv("WHEELHOUSE_RUNNER")
    hosted(store, sid)
    h = Hub(store, sdk=True)
    store.set_relaunch(sid, (None, None), 9e9, origin=origin)
    monkeypatch.setattr(hub.liveness, "is_alive", lambda *a: False)
    h.refresh()
    h.finish_relaunches()
    assert [r["id"] for r in launched] == ([sid] if adopted else []), desc
    assert (sid in store.relaunches()) != adopted, desc


def test_the_hub_takes_up_the_coordinators_compacting_relaunch(store, sid, coord, monkeypatch, launched):
    hosted(store, sid)
    h = Hub(store, sdk=True)
    store.set_relaunch(sid, (None, None), 9e9, 1234.0, origin=COORDINATOR)
    h.refresh()
    h.adopt_relaunches()
    assert sid in h.relaunching and h.compacting.get(sid) == 1234.0, "compacting first: compacting_relaunch's"


def test_the_hub_lets_go_of_a_relaunch_ended_elsewhere(store, sid, monkeypatch, launched):
    hosted(store, sid)
    h = Hub(store, sdk=True)
    h.relaunch_under_way(sid, (1, 2))
    store.abort_launch(sid)   # the coordinator's Interrupt, in its own process
    monkeypatch.setattr(hub.liveness, "is_alive", lambda *a: False)
    h.refresh()
    h.finish_relaunches()
    assert launched == [] and sid not in h.relaunching, "an aborted relaunch is never started again"


@pytest.mark.parametrize("how, status, code, op, keep, said, command, desc", [
    ("sdk", "live", None, None, "", "demo: compacting: asking what to keep", "compact", "hosted: asked what to keep"),
    ("sdk", "live", None, None, " the plan ", "demo: compacting with your instructions", "compact",
     "the person's words on what to keep"),
    ("tab", "live", None, None, "", "demo isn't running in the wheelhouse: nothing to compact", None, "a tab: refused"),
    ("sdk", "dead", None, None, "", "demo isn't running in the wheelhouse: nothing to compact", None,
     "not running: refused, never left for the next host"),
    ("sdk", "live", 1, None, "", "demo runs older wheelhouse code: Relaunch it, then Compact", None, "older code"),
    ("sdk", "live", None, "park", "", "demo: demo is busy", None, "busy: refused"),
])
def test_compact_session_does_what_compact_does(store, sid, coord, monkeypatch, how, status, code, op, keep, said,
                                                command, desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    hosted(store, sid, code=code, how=how)
    if op:
        store.request(sid, op)
    asked = said_by_person(store, coord, "compact demo")
    as_session(store, coord)
    assert mcp_server.compact_session("demo", asked, keep).startswith(said), desc
    row = store.session(sid)
    assert row["host_command"] == command, desc
    assert command is None or json.loads(row["compact_plan"])["notes"] == (keep.strip() or None), desc


@pytest.mark.parametrize("how, status, op, said, command, desc", [
    ("sdk", "live", None, "demo: interrupting", "interrupt", "hosted: its turn stops"),
    ("tab", "live", None, "demo: isn't running in the wheelhouse: nothing to interrupt", None, "a tab: no Interrupt"),
    ("sdk", "dead", None, "demo: isn't running in the wheelhouse", None, "not running, nothing under way"),
    ("sdk", "live", "park", "demo's park aborted", None, "a park asked for: called off"),
    ("sdk", "dead", "relaunch", "demo's Relaunch aborted: its host had been asked to stop", None,
     "a relaunch stopping its host: called off, never started again"),
])
def test_interrupt_session_does_what_interrupt_does(store, sid, coord, monkeypatch, how, status, op, said, command,
                                                    desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    hosted(store, sid, how=how)
    if op == "relaunch":
        store.set_relaunch(sid, (1, 2), 9e9, origin=COORDINATOR)
    elif op:
        store.request(sid, op)
    asked = said_by_person(store, coord, "interrupt demo")
    as_session(store, coord)
    assert mcp_server.interrupt_session("demo", asked).startswith(said), desc
    assert store.session(sid)["host_command"] == command, desc
    assert sid not in store.relaunches(), desc


@pytest.mark.parametrize("name, said, after, desc", [
    ("gws", "demo: renamed to gws", "gws", "a free name"),
    ("gws parked", "demo: isn't running: the person renames a session only while it runs", "demo",
     "not running: no Rename, as the button"),
    ("  gws   routing ", "demo: renamed to gws routing", "gws routing", "spaces collapsed"),
    ("demo", "demo: named demo already", "demo", "its own name: nothing to do"),
    ("OTHER", "a session named 'OTHER' already", "demo", "another's name, in any case: refused"),
    ("coordinator", "the coordinator's own name", "demo", "the coordinator's: refused"),
    ("  ", "name must say", "demo", "no name: refused"),
])
def test_rename_session_takes_a_free_name(store, sid, coord, tmp_path, monkeypatch, name, said, after, desc):
    store.create_session(str(tmp_path), name="other")
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "dead" if "parked" in name else "live")
    asked = said_by_person(store, coord, "rename demo")
    as_session(store, coord)
    if after == "demo" and not said.startswith("demo:"):
        with pytest.raises(Exception, match=said):
            mcp_server.rename_session("demo", name, asked)
    else:
        assert mcp_server.rename_session("demo", name, asked) == said, desc
    assert store.session(sid)["name"] == after, desc


@pytest.mark.parametrize("start, want, status, code, said, after, desc", [
    ("immediate", "queued", "live", None, "demo: answers now queue", "queued", "to queued, as Mode"),
    ("queued", "immediate", "live", None, "demo: answers now send", "immediate", "to immediate, as Mode"),
    ("queued", "queued", "live", None, "demo: queued already", "queued", "as it is: nothing to do"),
    ("immediate", "queued", "live", 1, "demo: runs code that sends every answer at once", "immediate",
     "older code that can't queue: as Mode's Can't queue"),
    ("immediate", "loud", "live", None, "mode must be immediate or queued", "immediate", "no such mode"),
])
def test_set_send_mode_does_what_mode_does(store, sid, coord, monkeypatch, start, want, status, code, said, after,
                                           desc):
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status)
    hosted(store, sid, code=code)
    store.set_mode(sid, start)
    asked = said_by_person(store, coord, "queue demo")
    as_session(store, coord)
    if want not in mcp_server.SEND_MODES:
        with pytest.raises(Exception, match=said):
            mcp_server.set_send_mode("demo", want, asked)
    else:
        assert mcp_server.set_send_mode("demo", want, asked).startswith(said), desc
    assert hub.mode(store.session(sid)) == after, desc


@pytest.mark.parametrize("what, value, how, sdk, said, changed, desc", [
    ("model", "claude-opus-5-5", "sdk", True, "demo: model", True, "hosted: set"),
    ("effort", "xhigh", "sdk", True, "demo: effort", True, "hosted: set"),
    ("model", "claude-opus-5-5", "tab", True, "demo runs in a tab: type /model there", False, "a tab: refused"),
    ("effort", "xhigh", "sdk", False, "demo's effort can't be changed here", False, "SDK mode off: refused"),
    ("model", "gpt-9", "sdk", True, "model must be one of", False, "a model models.py doesn't know"),
    ("effort", "huge", "sdk", True, "effort must be one of", False, "an effort models.py doesn't know"),
    ("model", "claude-opus-5-5", "dead", True, "demo: isn't running in the wheelhouse: its model is set while it runs",
     False, "a host not running: no Model, as the button"),
    ("effort", "xhigh", "shell", True, "demo: is out in a shell tab: type /effort there", False,
     "out in a shell tab: no Model, as the button"),
])
def test_set_model_and_effort_do_what_the_pickers_do(store, sid, coord, monkeypatch, sdk_on, what, value, how, sdk,
                                                      said, changed, desc):
    if not sdk:
        monkeypatch.setattr(features, "_flag", False)
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: "dead" if how == "dead" else "live")
    hosted(store, sid, how="sdk" if how in ("dead", "shell") else how)
    if how == "shell":
        store.set_shell(sid, "tab")
    asked = said_by_person(store, coord, f"set demo's {what}")
    as_session(store, coord)
    tool = getattr(mcp_server, f"set_{what}")
    if " must be " in said:
        with pytest.raises(Exception, match=said):
            tool("demo", value, asked)
    else:
        assert tool("demo", value, asked).startswith(said), desc
    assert (store.session(sid)[what] == value) == changed, desc
    if changed:
        assert tool("demo", value, asked).endswith("already"), f"{desc}: again, nothing to do"


@pytest.fixture
def forks(monkeypatch):
    """fork.copy and the fork's launch faked: the forks' ids, as copied, and the launches."""
    made, opened = [], []

    def copy(sid, cwd, name, into):
        made.append(f"f{len(made)}-{sid}"[:36])
        return made[-1]
    monkeypatch.setattr(hub.fork, "copy", copy)
    monkeypatch.setattr(launch, "open_host", lambda s, i, notice=True: opened.append(i))
    return SimpleNamespace(made=made, opened=opened)


@pytest.mark.parametrize("how, op, name, said, made, desc", [
    ("sdk", None, " gws  fork ", "forked demo as gws fork (", True, "hosted: a hosted fork, named as asked"),
    ("sdk", None, "", "forked demo as demo (fork) (", True, "no name given: Fork's own"),
    ("sdk", "forked", "", "forked demo as demo (fork 2) (", True, "no name given, Fork's taken: numbered"),
    ("sdk", None, "Other", "there is a session named 'Other' already", False, "a name taken, in any case"),
    ("tab", None, "gws", "demo: runs in a terminal tab, so its fork would too", False, "a tab: the person forks it"),
    ("sdk", "end", "gws", "demo is busy", False, "busy: refused"),
    ("sdk", "nothing", "gws", "demo: demo has no conversation to fork yet", False, "no conversation yet"),
])
def test_fork_session_does_what_fork_does(store, sid, coord, tmp_path, monkeypatch, sdk_on, forks, how, op, name,
                                          said, made, desc):
    store.create_session(str(tmp_path), name="other")
    hosted(store, sid, how=how)
    if op == "nothing":
        monkeypatch.setattr(hub.fork, "copy", lambda *a: (_ for _ in ()).throw(FileNotFoundError("none")))
    elif op == "forked":
        store.create_session(str(tmp_path), name="Demo (Fork)")   # an earlier fork, in any case
    elif op:
        store.request(sid, op)
    asked = said_by_person(store, coord, "fork demo")
    as_session(store, coord)
    assert said in mcp_server.fork_session("demo", asked, name), desc
    new = [s for s in store.sessions() if s["id"] in forks.made]
    assert [(s["name"], s["runner"], s["cwd"]) for s in new] == (
        [(" ".join(name.split()) or ("demo (fork 2)" if op == "forked" else "demo (fork)"), "sdk", str(tmp_path))]
        if made else []), desc
    assert forks.opened == [s["id"] for s in new], f"{desc}: launched hosted, never a tab"


@pytest.mark.parametrize("server, how, status, said, asked_of, desc", [
    ("github", "sdk", "live", "demo: reconnecting github", ["demo"], "a local server: this session only"),
    ("claude.ai Notion", "sdk", "live", "demo: reconnecting claude.ai Notion; and in 1 other session(s)",
     ["demo", "other"], "a connector: every hosted session that has it, as the dialog's"),
    ("github", "sdk", "dead", "demo isn't running in the wheelhouse: nothing to ask", [], "not running: refused"),
    ("github", "tab", "live", "demo isn't running in the wheelhouse: nothing to ask", [], "a tab: refused"),
    ("gitlab", "sdk", "live", "demo has no MCP server 'gitlab': it has claude.ai Notion, github", [],
     "a server it doesn't have"),
])
def test_reconnect_mcp_does_what_reconnect_does(store, sid, coord, tmp_path, monkeypatch, server, how, status, said,
                                                asked_of, desc):
    other = store.create_session(str(tmp_path), name="other")
    seen = [{"name": "github", "kind": "local"}, {"name": "claude.ai Notion", "kind": hub.MCP_CONNECTOR}]
    for s in (sid, other):
        hosted(store, s, how=how if s == sid else "sdk")
        store.set_mcp_status(s, seen)
    monkeypatch.setattr(mcp_server.liveness, "status", lambda s, **kw: status if s["id"] == sid else "live")
    asked = said_by_person(store, coord, "reconnect it")
    as_session(store, coord)
    if "no MCP server" in said:
        with pytest.raises(Exception, match=said):
            mcp_server.reconnect_mcp("demo", server, asked)
    else:
        assert mcp_server.reconnect_mcp("demo", server, asked).startswith(said), desc
    names = {sid: "demo", other: "other"}
    assert [names[s["id"]] for s in store.sessions() if json.loads(s["mcp_asks"] or "[]")] == asked_of, desc
