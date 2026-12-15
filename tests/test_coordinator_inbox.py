"""The coordinator's inbox, tidy-ups and digests (#413, .plan/coordinator.md): flag and unflag,
its inbox showing what it flagged from other sessions, tidy's approval check, and the daemon's
activity digests."""

import pytest
from textual.widgets import DataTable, TextArea

from claude_wheelhouse import features, mcp_server
from claude_wheelhouse.client import LocalClient
from claude_wheelhouse.hub import DIGEST_LINES, Hub, close_item
from claude_wheelhouse.store import COORDINATOR, PERMISSIONS_VERSION, PROTOCOL_VERSION
from claude_wheelhouse.tui import WheelhouseApp


@pytest.fixture
def coord(store, tmp_path):
    return store.create_session(str(tmp_path), name="coord", role=COORDINATOR, runner="sdk")


def as_session(store, sid):
    mcp_server._store, mcp_server._sid = store, sid


def inbox_keys(client, sid) -> set[tuple[str, str]]:
    return {(it["session_id"], it["ref"]) for it in client.inbox(sid).items}


# flag and unflag

@pytest.mark.parametrize("call, refused, desc", [
    (lambda: mcp_server.flag("demo", "T9", "why"), "no item T9 in demo", "an item the session hasn't"),
    (lambda: mcp_server.flag("demo", "T1", "  "), "why must say", "no reason given"),
    (lambda: mcp_server.flag("coord", "T1", "why"), "no other session named 'coord'", "its own items are in its inbox already"),
    (lambda: mcp_server.flag("nobody", "T1", "why"), "no other session named 'nobody'", "a session there isn't"),
    (lambda: mcp_server.unflag("demo", "T1"), "demo T1 isn't flagged", "unflag of one never flagged"),
])
def test_flag_refusals(store, sid, coord, call, refused, desc):
    store.post_item(sid, "task", "build it")
    as_session(store, coord)
    with pytest.raises(Exception, match=refused):
        call()
    assert store.flagged(coord) == [], desc


def test_flag_then_unflag(store, sid, coord):
    store.post_item(sid, "task", "build it")
    as_session(store, coord)
    assert mcp_server.flag("demo", "T1", "it blocks\nthe merge") == "flagged demo T1"
    assert mcp_server.flag("demo", "T1", "it blocks the release") == "flagged demo T1", "flagged again: why changed"
    assert [(r["ref"], r["flag_why"]) for r in store.flagged(coord)] == [("T1", "it blocks the release")]
    assert mcp_server.unflag("demo", "T1") == "unflagged demo T1"
    assert store.flagged(coord) == [] and store.item(sid, "T1")["status"] == "todo", "the item itself left alone"


# its inbox

@pytest.mark.parametrize("ref, change, shown, desc", [
    ("T1", None, True, "flagged: in the coordinator's inbox"),
    ("T1", lambda s, sid: s.update_item(sid, "T1", status="done"), True, "settled, still in sight"),
    ("T1", lambda s, sid: s.update_item(sid, "T1", status="done") or s.dismiss(sid, "T1"), False,
     "dismissed: drops out"),
    ("T1", lambda s, sid: close_item(s, sid, "T1", True), False, "Delete pressed on it: drops out"),
    ("Q1", lambda s, sid: s.update_item(sid, "Q1", status="closed"), False, "its question closed: drops out"),
    ("Q1", lambda s, sid: s.set_parked(sid, True), True, "its session parked: still flagged"),
])
def test_the_coordinators_inbox(store, sid, coord, ref, change, shown, desc):
    store.post_item(sid, "task", "build it")
    store.post_item(sid, "question", "which db?")
    store.post_item(sid, "task", "not flagged")
    store.post_item(coord, "task", "its own")
    as_session(store, coord)
    mcp_server.flag("demo", ref, "the person needs it")
    if change:
        change(store, sid)
    keys = inbox_keys(LocalClient(store), coord)
    assert (coord, "T1") in keys and (sid, "T2") not in keys, f"{desc}: its own, never what it didn't flag"
    assert ((sid, ref) in keys) == shown, desc
    assert (sid, "T1") not in inbox_keys(LocalClient(store), None) - inbox_keys(LocalClient(store), sid), \
        f"{desc}: every other inbox as ever"


@pytest.mark.anyio
@pytest.mark.both
async def test_a_flagged_row_acts_on_its_owners_item(store, sid, coord, monkeypatch):
    from claude_wheelhouse import liveness
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: "live")
    store.db.execute("UPDATE sessions SET code_version = ?", (PROTOCOL_VERSION,))
    q = store.post_item(sid, "question", "which db?", "Postgres or SQLite?")
    store.post_item(sid, "task", "not flagged")
    store.post_item(coord, "task", "its own")
    store.flag(coord, sid, q, "the merge waits on it")
    app = WheelhouseApp(store)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        app.follow(coord)
        await pilot.pause()
        items = app.query_one("#items", DataTable)
        keys = [k for k in items.keys() if not k.endswith("|")]
        assert set(keys) == {f"{coord}|T1", f"{sid}|{q}"}, keys
        title = str(items.get_row(f"{sid}|{q}")[-1])
        assert title == "demo: which db?", title
        assert str(items.get_row(f"{coord}|T1")[-1]) == "its own", "its own rows unprefixed"
        items.move_cursor(row=items.get_row_index(f"{sid}|{q}"))
        await pilot.pause()
        assert app.selected == (sid, q)
        assert ("note", "_Flagged by the coordinator: the merge waits on it_") in app.detail.blocks, "Detail's reason"
        app.query_one("#answer", TextArea).text = "SQLite"
        await pilot.press("ctrl+enter")
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
    assert [m["body"] for m in store.pending(sid)] == ["SQLite"], "the answer went to the owning session"
    assert store.pending(coord) == [], "never to the coordinator"


@pytest.mark.anyio
@pytest.mark.parametrize("selected, expected, desc", [
    ("flagged", "owner", "a flagged item: its own session's"),
    ("own", "coord", "its own item: the coordinator's"),
    ("gone", "coord", "a flagged item whose session has gone: the coordinator's, as focus_sid keeps it"),
])
async def test_the_send_bar_follows_a_flagged_item(store, sid, coord, selected, expected, desc):
    store.post_item(sid, "task", "build it")
    store.post_item(coord, "task", "its own")
    store.flag(coord, sid, "T1", "the merge waits on it")
    app = WheelhouseApp(store)
    async with app.run_test(size=(160, 40)) as pilot:
        await pilot.pause()
        app.follow(coord)
        await pilot.pause()
        app.selected = {"flagged": (sid, "T1"), "own": (coord, "T1"), "gone": ("not-a-session", "T1")}[selected]
        assert app.bar_session(app.screen) == {"owner": sid, "coord": coord}[expected], desc


# tidy

def answered(store, coord, by_person=True, status="answered") -> str:
    """A tidy-up question of the coordinator's, answered: by the person's own message, or not."""
    ref = store.post_item(coord, "question", "tidy up demo?")
    if by_person:
        store.send(coord, "yes, all of it", ref)
    store.update_item(coord, ref, status=status)
    return ref


@pytest.mark.parametrize("approval, refused, desc", [
    ("", "approval must be the ref of your tidy-up question", "no approval"),
    ("Q9", "approval Q9 isn't one of your own questions", "a question it never posted"),
    ("T1", "approval T1 isn't one of your own questions", "its own task, not a question"),
    ("Q1", "approval Q1 is open, not answered", "its question, not yet answered"),
    ("Q2", "approval Q2 is closed", "its question, closed unanswered"),
    ("Q3", "approval Q3 has no answer from the person", "marked answered by the coordinator alone"),
    ("Q4", None, "its question, answered by the person"),
    ("#Q4", None, "its question, as #Q4"),
])
def test_tidy_needs_an_answered_question_of_its_own(store, sid, coord, approval, refused, desc):
    store.post_item(sid, "task", "done with", status="done")
    for _ in range(4):   # demo has Q1 to Q4 too: never the coordinator's approval
        store.post_item(sid, "question", "the other session's own")
    store.post_item(coord, "task", "its own task")
    store.post_item(coord, "question", "tidy up demo?")                       # Q1: open
    answered(store, coord, by_person=False, status="closed")                   # Q2
    answered(store, coord, by_person=False)                                    # Q3
    answered(store, coord)                                                     # Q4
    as_session(store, coord)
    if refused:
        with pytest.raises(Exception, match=refused):
            mcp_server.tidy({"demo": ["T1"]}, approval)
        assert store.item(sid, "T1")["dismissed"] is None, f"{desc}: nothing cleared"
    else:
        assert mcp_server.tidy({"demo": ["T1"]}, approval).splitlines() == [
            "tidied 1 in demo: T1", "Q4 closed: a next tidy needs a fresh yes"], desc
        assert store.item(sid, "T1")["dismissed"] == "done", desc


def test_an_approval_is_used_once(store, sid, coord):
    store.post_item(sid, "task", "one", status="done")
    store.post_item(sid, "task", "two", status="done")
    ok = answered(store, coord)
    as_session(store, coord)
    mcp_server.tidy({"demo": ["T1"]}, ok)
    assert store.item(coord, ok)["status"] == "closed", "the approval closed once used"
    with pytest.raises(Exception, match=f"approval {ok} is closed"):
        mcp_server.tidy({"demo": ["T2"]}, ok)
    assert store.item(sid, "T2")["dismissed"] is None, "a second tidy needs a fresh yes"


def test_a_tidy_that_clears_nothing_keeps_the_approval(store, sid, coord):
    store.post_item(sid, "task", "under way", status="running")
    ok = answered(store, coord)
    as_session(store, coord)
    assert mcp_server.tidy({"demo": ["T1", "T9"]}, ok).splitlines()[-1] == f"{ok} kept: nothing was cleared"
    assert store.item(coord, ok)["status"] == "answered", "the yes is not spent on a no-op"


def test_tidy_does_what_delete_does_and_skips_the_rest(store, sid, coord):
    store.post_item(sid, "task", "done with", status="done")                      # T1: dismissed
    store.post_item(sid, "task", "kept", status="done", pinned=True)              # T2: pinned, skipped
    store.post_item(sid, "task", "parent", status="done")                         # T3: its child an open question
    store.post_item(sid, "task", "under way", status="running")                   # T4: Delete refuses it
    store.post_item(sid, "task", "stuck", status="blocked")                       # T5: and this
    store.post_item(sid, "question", "still open")                                # Q1: skipped
    store.post_item(sid, "question", "under the parent")                          # Q2
    store.post_item(sid, "question", "answered already", status="answered")       # Q3: closed
    store.post_item(sid, "decision", "chose sqlite", why="local; undo by config")  # D1: closed
    store.db.execute("UPDATE items SET parent_ref = 'T3' WHERE session_id = ? AND ref = 'Q2'", (sid,))
    ok = answered(store, coord)
    as_session(store, coord)
    said = mcp_server.tidy({"demo": ["T1", "T2", "T3", "T4", "T5", "Q1", "Q3", "D1", "T7", "T1"]}, ok)
    assert said.splitlines()[0] == (
        "tidied 3 in demo: T1, Q3, D1; skipped T2 (pinned), T3 (an open question under it, waiting on the person), "
        "T4 (a running task: its status is its session's to set), T5 (a blocked task: its status is its session's "
        "to set), Q1 (an open question, waiting on the person), T7 (no such item)"), said
    status = {r["ref"]: (r["status"], r["dismissed"]) for r in store.items(sid)}
    assert status["T1"] == ("done", "done") and status["D1"][0] == "closed" and status["Q3"][0] == "closed", status
    assert status["Q1"] == status["Q2"] == ("open", None) and status["T2"] == status["T3"] == ("done", None), status
    assert status["T4"] == ("running", None) and status["T5"] == ("blocked", None), status


def test_tidy_checks_every_session_before_clearing(store, sid, coord):
    store.post_item(sid, "task", "done with", status="done")
    ok = answered(store, coord)
    as_session(store, coord)
    with pytest.raises(Exception, match="no other session named 'nobody'"):
        mcp_server.tidy({"demo": ["T1"], "nobody": ["T1"]}, ok)
    assert store.item(sid, "T1")["dismissed"] is None and store.item(coord, ok)["status"] == "answered", \
        "nothing cleared, the approval kept"


# digests

@pytest.fixture
def digests(store, coord, monkeypatch):
    """A hub whose coordinator is live, its clocks the test's: (hub, the coordinator's notices,
    the store time, a dict to set "now" in)."""
    monkeypatch.setenv("WHEELHOUSE_COORDINATOR_EVERY", "5")
    hub = Hub(store)
    hub.sessions = store.sessions()
    hub.statuses = {s["id"]: "live" for s in hub.sessions}
    clock = {"now": "2026-12-12T11:00:00+00:00"}
    monkeypatch.setattr("claude_wheelhouse.hub.store_now", lambda: clock["now"])

    def notices():
        return [m["body"] for m in store.db.execute(
            "SELECT body FROM messages WHERE session_id = ? AND kind = 'notice' ORDER BY id", (coord,))]
    return hub, notices, clock


def at_minute(store, sid, ref, minute):
    store.db.execute("UPDATE items SET updated_at = ? WHERE session_id = ? AND ref = ?",
                     (f"2026-12-12T11:{minute:02d}:30+00:00", sid, ref))


def test_digest_cadence(store, sid, coord, digests):
    hub, notices, clock = digests
    hub.digest_coordinator(at=0)                     # first sight: the window starts at 11:00
    store.post_item(sid, "task", "build it")
    at_minute(store, sid, "T1", 0)
    store.post_item(coord, "task", "its own, never in a digest")
    clock["now"] = "2026-12-12T11:05:00+00:00"
    hub.digest_coordinator(at=60)
    assert notices() == [], "within 5 minutes: nothing yet"
    hub.digest_coordinator(at=300)
    assert notices() == ["Activity since 11:00Z:\ndemo T1 task [todo] build it"]
    clock["now"] = "2026-12-12T11:10:00+00:00"
    hub.digest_coordinator(at=400)
    hub.digest_coordinator(at=600)
    assert len(notices()) == 1, "nothing changed since: no digest"
    store.update_item(sid, "T1", status="done")
    at_minute(store, sid, "T1", 11)
    clock["now"] = "2026-12-12T11:15:00+00:00"
    hub.digest_coordinator(at=700)
    assert len(notices()) == 1, "within 5 minutes of the last look"
    hub.digest_coordinator(at=900)
    assert notices()[1] == "Activity since 11:05Z:\ndemo T1 task [done] build it", notices()


def test_digest_leaves_out_what_was_cleared(store, sid, coord, digests):
    hub, notices, clock = digests
    hub.digest_coordinator(at=0)
    for i in range(3):
        store.post_item(sid, "task", f"t{i}", status="done")
    store.post_item(sid, "question", "kept open")
    close_item(store, sid, "T1", True)                       # the person's Delete
    store.update_item(sid, "T2", status="dropped")
    close_item(store, sid, "T2", True)                       # a tidy's, the same call
    for ref in ("T1", "T2", "T3", "Q1"):
        at_minute(store, sid, ref, 1)
    clock["now"] = "2026-12-12T11:05:00+00:00"
    hub.digest_coordinator(at=300)
    assert notices() == ["Activity since 11:00Z:\ndemo T3 task [done] t2\ndemo Q1 question [open] kept open"], notices()


@pytest.mark.parametrize("every, change, desc", [
    ("0", None, "WHEELHOUSE_COORDINATOR_EVERY=0: never"),
    ("5", lambda s, hub, c: s.set_parked(c, True), "parked"),
    ("5", lambda s, hub, c: hub.statuses.update({c: "dead"}), "dead"),
    ("5", lambda s, hub, c: s.db.execute("UPDATE sessions SET compaction = 'compacting' WHERE id = ?", (c,)),
     "compacting"),
])
def test_no_digest(store, sid, coord, digests, monkeypatch, every, change, desc):
    hub, notices, clock = digests
    monkeypatch.setenv("WHEELHOUSE_COORDINATOR_EVERY", every)
    hub.digest_every = features.coordinator_every() * 60
    hub.digest_coordinator(at=0)
    store.post_item(sid, "task", "build it")
    at_minute(store, sid, "T1", 0)
    if change:
        change(store, hub, coord)
        hub.sessions = store.sessions()
    clock["now"] = "2026-12-12T11:10:00+00:00"
    hub.digest_coordinator(at=600)
    assert notices() == [], desc


def test_digest_lists_at_most_its_lines(store, sid, coord, digests):
    hub, notices, clock = digests
    hub.digest_coordinator(at=0)
    clock["now"] = "2026-12-12T11:05:00+00:00"
    for i in range(DIGEST_LINES + 3):
        at_minute(store, sid, store.post_item(sid, "task", f"t{i}"), 0)
    hub.digest_coordinator(at=300)
    lines = notices()[0].splitlines()
    assert len(lines) == DIGEST_LINES + 2 and lines[-1].startswith("... and 3 more: list_all_items("), lines[-1]


# permission prompts told to the coordinator (#423)

@pytest.fixture
def proxy(store, sid, coord, digests):
    """digests' hub, its coordinator on this protocol: (hub, its notices)."""
    store.db.execute("UPDATE sessions SET code_version = ? WHERE id = ?", (PROTOCOL_VERSION, coord))
    hub, notices, _ = digests
    hub.sessions = store.sessions()
    return hub, notices


RAISED = "Permission prompts waiting on the person (read_item gives the full call):"
SETTLED = "Answered elsewhere or withdrawn, so close your question on each:"


def test_permissions_told_as_a_burst_then_answered_elsewhere(store, sid, coord, proxy):
    hub, notices = proxy
    store.post_permission(sid, "Bash: rm -rf build", "body")
    hub.tell_permissions(at=0)
    store.post_permission(sid, "Bash: make", "body", offers_rule=True)
    hub.tell_permissions(at=1)
    hub.tell_permissions(at=2.5)
    assert notices() == [], "a burst still arriving: held"
    hub.tell_permissions(at=3)
    assert notices() == [f"{RAISED}\ndemo P1: Bash: rm -rf build\ndemo P2: Bash: make (always offered)"]
    hub.tell_permissions(at=10)
    assert len(notices()) == 1, "each told once"
    store.answer_permission(sid, "P1", "allow")                    # the person's own button
    store.answer_permission(sid, "P2", "deny", by=COORDINATOR)     # the coordinator's answer_permission
    hub.tell_permissions(at=11)
    hub.tell_permissions(at=13)
    assert notices()[1:] == [f"{SETTLED}\ndemo P1 (allowed)"], "its own answer never told back"
    hub.tell_permissions(at=20)
    assert len(notices()) == 2, "nothing more"


def test_a_prompt_answered_before_it_is_told_is_never_told(store, sid, coord, proxy):
    hub, notices = proxy
    store.post_permission(sid, "Bash: ls", "body")
    hub.tell_permissions(at=0)
    store.answer_permission(sid, "P1", "allow")
    hub.tell_permissions(at=5)
    assert notices() == []


def test_a_steady_stream_is_told_within_the_hold(store, sid, coord, proxy):
    hub, notices = proxy
    for t in range(11):
        store.post_permission(sid, f"Bash: step {t}", "body")
        hub.tell_permissions(at=t)
    assert len(notices()) == 1 and notices()[0].count("\ndemo P") == 11, notices()


@pytest.mark.parametrize("change, desc", [
    (lambda s, hub, c: s.set_parked(c, True), "parked"),
    (lambda s, hub, c: hub.statuses.update({c: "dead"}), "dead"),
    (lambda s, hub, c: s.db.execute("UPDATE sessions SET compaction = 'compacting' WHERE id = ?", (c,)), "compacting"),
    (lambda s, hub, c: s.db.execute("UPDATE sessions SET code_version = ? WHERE id = ?", (PERMISSIONS_VERSION - 1, c)),
     "older code: it has no answer_permission"),
    (lambda s, hub, c: s.post_permission(c, "Bash: ls", "body") and None, "its own prompt, answered as any session's"),
])
def test_permissions_not_told(store, sid, coord, proxy, change, desc):
    hub, notices = proxy
    if "own" not in desc:
        store.post_permission(sid, "Bash: ls", "body")
    change(store, hub, coord)
    hub.sessions = store.sessions()
    hub.tell_permissions(at=0)
    hub.tell_permissions(at=5)
    assert notices() == [], desc


def test_the_digest_leaves_permissions_to_tell_permissions(store, sid, coord, digests):
    hub, notices, clock = digests
    hub.digest_coordinator(at=0)
    store.post_item(sid, "task", "build it")
    store.post_permission(sid, "Bash: ls", "body")
    at_minute(store, sid, "T1", 1)
    at_minute(store, sid, "P1", 1)
    clock["now"] = "2026-12-12T11:05:00+00:00"
    hub.digest_coordinator(at=300)
    assert notices() == ["Activity since 11:00Z:\ndemo T1 task [todo] build it"], notices()


def test_a_later_protocol_still_tells_a_coordinator_with_answer_permission(store, sid, coord, proxy, monkeypatch):
    hub, notices = proxy
    store.db.execute("UPDATE sessions SET code_version = ? WHERE id = ?", (PERMISSIONS_VERSION, coord))
    monkeypatch.setattr("claude_wheelhouse.store.PROTOCOL_VERSION", PERMISSIONS_VERSION + 5)
    hub.sessions = store.sessions()
    store.post_permission(sid, "Bash: ls", "body")
    hub.tell_permissions(at=0)
    hub.tell_permissions(at=5)
    assert notices() == [f"{RAISED}\ndemo P1: Bash: ls"], "pinned to PERMISSIONS_VERSION, not the newest protocol"


def test_the_local_hub_tells_permissions_at_each_tick(store, monkeypatch):
    called = []
    client = LocalClient(store)
    monkeypatch.setattr(client, "tell_permissions", lambda: called.append(True))
    client.background()
    assert called == [True], "--local: told as the daemon's tick tells it"
