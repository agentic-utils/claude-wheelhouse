"""The hub on its own, with no Textual: what it keeps, decides and says."""

import json
import os
import sqlite3
import time
from types import SimpleNamespace
from datetime import datetime, timezone

import pytest

from claude_wheelhouse import fork as fork_mod, host as host_mod, hub as hub_mod, launch, liveness, models, plan_usage, quickshell, subagents, transcript, transcript_usage, tutorial, whatsnew
from claude_wheelhouse.hub import Hub
from claude_wheelhouse import store as store_mod
from claude_wheelhouse.store import PROTOCOL_VERSION, Store, Busy, SessionGone, compacting_now, mode as store_mode

from conftest import LIVE_MODELS

real_open_session = launch.open_session   # before any test stubs it


@pytest.fixture
def hub(store):
    return Hub(store)


def test_the_hub_never_imports_textual():
    import subprocess
    import sys
    code = "import sys, claude_wheelhouse.hub; print(any(m.startswith('textual') for m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "False"


@pytest.fixture
def heard(hub):
    """What the hub says to every listener: only what it does by itself."""
    said = []
    hub.listen(lambda e: said.append((e.text, e.severity)))
    return said


def told(done):
    """What a command says to the surface that gave it."""
    return [(e.text, e.severity) for e in done.notices]


@pytest.mark.parametrize("status, requested, relaunching, shown, desc", [
    ("live", None, False, "live", "as liveness has it"),
    ("live", "park", False, "parking", "a running session asked to park"),
    ("dead", "end", False, "dead", "a dead one's request waits: it shows dead"),
    ("live", None, True, "relaunching", "Relaunch under way outranks the rest"),
])
def test_shown_status(hub, store, sid, monkeypatch, status, requested, relaunching, shown, desc):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    if requested:
        store.request(sid, requested)
    if relaunching:
        hub.relaunching[sid] = (0.0, (1, 1))
    hub.refresh()
    assert hub.shown_status(sid) == shown, desc


def host(store, sid, pid=4242):
    store.set_runner(sid, "sdk")
    store.db.execute("UPDATE sessions SET claude_pid = ?, claude_start = 1, boot_id = 'b'", (pid,))
    store.mark_version(sid)   # on current code: an older host can't compact (#244)


@pytest.mark.parametrize("asked, stops, wait, launched, said, desc", [
    ((4242, 1), True, 30, ["open"], "relaunched demo", "stopped, then started again once gone"),
    ((4242, 1), False, 0, [], "didn't stop within 0s", "a host that won't stop is given up on, and said so"),
    ((9999, 1), True, 30, [], "started again meanwhile", "only the host the confirm was about is stopped"),
])
def test_relaunch_stops_the_host_then_starts_it_again(hub, store, sid, heard, monkeypatch, asked, stops, wait,
                                                      launched, said, desc):
    host(store, sid)
    alive, calls = {4242}, []
    monkeypatch.setattr(hub_mod.os, "kill", lambda pid, sig: stops and alive.discard(pid))
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: pid in alive)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live" if s["claude_pid"] in alive else "dead")
    monkeypatch.setattr(hub_mod, "RELAUNCH_WAIT", wait)
    monkeypatch.setattr(launch, "open_session", lambda store, sid, may_tab=True: calls.append("open"))
    hub.refresh()
    stopping = told(hub.stop_host(sid, asked))
    hub.refresh()
    hub.finish_relaunches()
    assert calls == launched, desc
    assert any(said in text for text, _ in stopping + heard), f"{desc}: {stopping} {heard}"
    assert sid not in hub.relaunching or asked != (4242, 1), f"{desc}: done with, either way"


def test_relaunch_of_a_dead_session_unparks_it(hub, store, sid, heard, monkeypatch):
    monkeypatch.setattr(launch, "restore_session", lambda store, sid, sdk=None, may_tab=True: None)
    store.set_parked(sid, True)
    done = hub.relaunch(sid)
    assert done.ok and not store.session(sid)["parked"]
    assert (told(done), heard) == ([("relaunching", "information")], [])


def test_a_launch_that_fails_is_said_as_an_error(hub, sid, heard, monkeypatch):
    def refuse(store, sid, may_tab=True):
        raise RuntimeError("already running")
    monkeypatch.setattr(launch, "open_session", refuse)
    done = hub.open_session(sid)
    assert not done.ok
    assert (told(done), heard) == ([("already running", "error")], [])


def test_a_relaunch_the_hub_finishes_is_said_to_every_listener(hub, store, sid, heard, monkeypatch):
    host(store, sid)
    monkeypatch.setattr(liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch, "open_session", lambda store, sid, may_tab=True: None)
    hub.refresh()
    hub.relaunch_under_way(sid, (4242, 1))   # kept in the store too, as a Relaunch is (adopt_relaunches)
    hub.finish_relaunches()
    assert heard == [("relaunched demo", "information")]


@pytest.mark.parametrize("stops, wait, launched, said, desc", [
    (True, 30, ["open"], "relaunched demo", "its host gone meanwhile: started again"),
    (False, 0, [], "didn't stop within 0s", "still up by its deadline: given up on, and said so"),
])
def test_a_relaunch_under_way_is_carried_on_by_a_hub_started_again(store, sid, monkeypatch, stops, wait, launched,
                                                                   said, desc):
    host(store, sid)
    alive, calls = {4242}, []
    monkeypatch.setattr(hub_mod.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: pid in alive)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live" if s["claude_pid"] in alive else "dead")
    monkeypatch.setattr(hub_mod, "RELAUNCH_WAIT", wait)
    monkeypatch.setattr(launch, "open_session", lambda store, sid, may_tab=True: calls.append("open"))
    first = Hub(store)
    first.refresh()
    assert first.stop_host(sid, (4242, 1)).ok
    if stops:
        alive.clear()
    again, heard = Hub(store), []   # the first one gone with it under way: a daemon restarted
    again.listen(lambda e: heard.append(e.text))
    assert sid in again.relaunching, desc
    again.refresh()
    again.finish_relaunches()
    assert calls == launched, desc
    assert any(said in text for text in heard), f"{desc}: {heard}"
    assert sid not in again.relaunching and store.relaunches() == {}, f"{desc}: done with, here and in the store"


def crash(store, sid, ago=0.0, relaunched=None):
    """A host crash ago seconds back; relaunched: settled already, as the hub relaunched it or not."""
    at = datetime.fromtimestamp(time.time() - ago, timezone.utc).isoformat(timespec="microseconds")
    store.db.execute("INSERT INTO host_crashes (session_id, at, why, outcome, relaunched) VALUES (?, ?, 'boom', ?, ?)",
                     (sid, at, None if relaunched is None else "done", int(bool(relaunched))))


@pytest.mark.parametrize("setup, launched, line, note, severity, desc", [
    (lambda s, sid, h, mp: None, ["host"], hub_mod.CRASH_RELAUNCHED, True, "error", "a fresh crash: relaunched and told"),
    (lambda s, sid, h, mp: [crash(s, sid, 60 * k, True) for k in (1, 2, 3)], [], "✖ Not relaunched: the host crashed 4",
     False, "error", "a fourth crash in 10 minutes: left stopped, said in red"),
    (lambda s, sid, h, mp: [crash(s, sid, 60 * k, True) for k in (1, 2, 11)], ["host"], hub_mod.CRASH_RELAUNCHED, True,
     "error", "relaunches older than the window don't count"),
    (lambda s, sid, h, mp: s.set_parked(sid, True), [], "Not relaunched automatically: it was parked", False, None,
     "a parked session isn't brought back"),
    (lambda s, sid, h, mp: h.relaunching.update({sid: (float("inf"), (4242, 1))}), [], "a Relaunch was under way",
     False, None, "a Relaunch carries it on itself"),
    (lambda s, sid, h, mp: mp.setattr(liveness, "status", lambda row, **kw: "starting"), [], "a Relaunch was under way",
     False, None, "a launch already starting (the person's Relaunch): left to it, never failed"),
])
def test_a_crashed_host_is_relaunched_and_told(hub, store, sid, heard, monkeypatch, setup, launched, line, note,
                                               severity, desc):
    host(store, sid)
    calls = []
    monkeypatch.setattr(liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch, "open_host", lambda store, sid, notice=True: calls.append("host" if not notice else "x"))
    crash(store, sid)
    hub.refresh()
    setup(store, sid, hub, monkeypatch)
    hub.refresh()
    hub.relaunch_crashed()
    assert calls == launched, desc
    latest = store.crashes(sid)[-1]
    assert line in latest["outcome"], f"{desc}: {latest['outcome']}"
    notes = [m["body"] for m in store.pending(sid) if m["kind"] == "notice"]
    assert bool(notes) == note and all("crashed" in n and "boom" in n for n in notes), f"{desc}: {notes}"
    assert [sev for text, sev in heard if "crashed" in text] == ([severity] if severity else []), f"{desc}: {heard}"
    hub.relaunch_crashed()
    assert calls == launched, f"{desc}: acted on once"


def test_a_crash_loops_note_waits_once(hub, store, sid, monkeypatch):
    host(store, sid)
    monkeypatch.setattr(liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch, "open_host", lambda store, sid, notice=True: None)
    for _ in range(2):   # Claude Code not starting, twice: its note never claimed between
        crash(store, sid)
        hub.refresh()
        hub.relaunch_crashed()
    assert sum(m["kind"] == "notice" for m in store.pending(sid)) == 1, [dict(c) for c in store.crashes(sid)]
    assert [c["relaunched"] for c in store.crashes(sid)] == [1, 1], "both relaunched"


@pytest.mark.parametrize("before, then, activity, crashed, desc", [
    ("live", "dead", "running Bash: make test", True, "killed mid-turn (SIGKILL, out of memory): a crash"),
    ("live", "dead", "idle", True, "killed while idle: a crash too"),
    ("dead", "dead", "running Bash: make test", False, "dead at the hub's start (a reboot): the person's to relaunch"),
    ("live", "dead", "", False, "a deliberate stop leaves its line empty"),
    ("live", "dead", "stopped: boom", False, "a crash the host recorded itself: not twice"),
    ("live", "park", "idle", False, "parked: never a crash"),
])
def test_a_host_that_dies_unwarned_is_a_crash(hub, store, sid, monkeypatch, before, then, activity, crashed, desc):
    host(store, sid)
    store.set_activity(sid, activity)
    state = {"st": before}
    monkeypatch.setattr(liveness, "status", lambda s, **kw: state["st"])
    monkeypatch.setattr(liveness, "is_alive", lambda *a: state["st"] == "live")
    calls = []
    monkeypatch.setattr(launch, "open_host", lambda store, sid, notice=True: calls.append("host"))
    hub.refresh()
    hub.finish_relaunches()
    if then == "park":
        store.set_parked(sid, True)
    state["st"] = "dead"
    hub.refresh()
    hub.finish_relaunches()
    assert [c["why"] for c in store.crashes(sid) if c["why"] == hub_mod.DIED] == ([hub_mod.DIED] if crashed else []), desc
    assert calls == (["host"] if crashed else []), f"{desc}: relaunched as any crash is"


@pytest.mark.parametrize("ago, alive, settled, desc", [
    (5, True, False, "its host still going (stopping): waited for"),
    (hub_mod.CRASH_FRESH + 60, False, True, "found late, the wheelhouse down meanwhile: left for the person"),
    (hub_mod.CRASH_FRESH + 60, True, True, "running again long after: left"),
])
def test_a_crash_is_relaunched_only_once_its_host_has_gone_and_while_fresh(hub, store, sid, monkeypatch, ago, alive,
                                                                           settled, desc):
    host(store, sid)
    calls = []
    monkeypatch.setattr(liveness, "is_alive", lambda *a: alive)
    monkeypatch.setattr(launch, "open_host", lambda store, sid, notice=True: calls.append("host"))
    crash(store, sid, ago)
    hub.refresh()
    hub.relaunch_crashed()
    assert calls == [], desc
    assert (store.crashes(sid)[-1]["outcome"] is not None) == settled, desc


def test_a_crash_and_what_was_done_show_in_the_conversation(hub, store, sid, monkeypatch):
    crash(store, sid, 30, True)
    store.db.execute("UPDATE host_crashes SET outcome = ?, outcome_at = at", (hub_mod.CRASH_RELAUNCHED,))
    crash(store, sid, 10)
    entries = hub_mod.crash_entries(store.crashes(sid))
    assert [(e.who, e.text) for e in entries] == [("crash", "✖ The host crashed: boom"),
                                                  ("note", hub_mod.CRASH_RELAUNCHED),
                                                  ("crash", "✖ The host crashed: boom")]
    assert transcript.entry_block(entries[0])[1].startswith("✖ The host crashed: boom · ")
    store.end(sid)
    assert store.crashes(sid) == [], "gone with its session"


def test_a_relaunch_found_past_its_deadline_is_let_go_and_said(store, sid, monkeypatch):
    host(store, sid)
    store.set_parked(sid, True)
    store.set_relaunch(sid, (4242, 1), time.time() - 86400)   # a day ago: the machine was off
    calls, heard = [], []
    monkeypatch.setattr(liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch, "open_session", lambda store, sid, may_tab=True: calls.append("open"))
    monkeypatch.setattr(launch, "restore_session", lambda store, sid, sdk=None, may_tab=True: calls.append("restore"))
    hub = Hub(store)
    hub.listen(lambda e: heard.append((e.text, e.severity)))
    hub.refresh()
    hub.finish_relaunches()
    assert calls == [], "never started again by itself"
    assert heard == [("demo wasn't relaunched: Relaunch it", "warning")]
    assert sid not in hub.relaunching and store.relaunches() == {} and store.session(sid)["parked"]


@pytest.mark.parametrize("parked, status, read, desc", [
    (False, "live", True, "a running session's context is read"),
    (False, "dead", True, "so is a dead one's, once"),
    (True, "live", True, "and a parked one that is running"),
    (True, "dead", False, "not a parked dead one"),
])
def test_which_contexts_are_read_and_said(hub, store, sid, monkeypatch, parked, status, read, desc):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    store.set_parked(sid, parked)
    groups, landed = [], []
    hub.spawn = lambda work, group: (groups.append(group), work())
    hub.listen(lambda e: e.kind == "landed" and landed.append(e.sid))
    hub.refresh()
    hub.read_contexts()
    assert (sid in hub.contexts, groups, landed) == (read, ["contexts"] * read, [sid] * read), desc


def test_a_failing_subagent_sync_is_said_once_per_error(hub, store, sid, heard, monkeypatch):
    errors = iter(["disk gone", "disk gone", "locked"])

    def failing(self, *a, **k):
        raise OSError(next(errors))
    monkeypatch.setattr(subagents.AgentWatcher, "sync", failing)
    for _ in range(4):
        hub.refresh()
        hub.watch_agents()
    assert heard == [("demo: couldn't track subagents: disk gone", "warning"),
                     ("demo: couldn't track subagents: locked", "warning")]


def test_a_conversation_is_none_once_its_session_has_gone(hub, store, sid):
    assert hub.conversation(sid) is not None
    store.end(sid)
    assert hub.conversation(sid) is None


def test_a_general_message_shows_from_queued_to_taken(hub, store, sid, projects):
    """Queued, then sending from Ctrl+S until the session takes it up, through Claude Code
    holding it, then the person's words in the conversation: never gone in between."""
    path = projects / "projects" / "demo" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")

    def write(*recs):
        with path.open("a") as f:
            f.writelines(json.dumps(r) + "\n" for r in recs)

    def mine():
        return [md.split("\n\n", 1) for who, md in hub.conversation(sid) if who == "you"]

    store.queue(sid, "ship it")
    assert mine() == [["**you · queued**", "ship it"]]
    store.dispatch(sid)
    assert mine() == [["**you · sending**", "ship it"]], "sent, not yet passed on"
    store.confirm(store.claim(sid))
    turn = "[wheelhouse] from doug (general):\nship it"
    write({"type": "queue-operation", "operation": "enqueue", "content": turn})
    assert mine() == [["**you · sending**", "ship it"]], "passed on, Claude Code holding it"
    write({"type": "attachment", "attachment": {"type": "queued_command", "prompt": turn, "commandMode": "prompt"}},
          {"type": "queue-operation", "operation": "remove", "content": turn})
    assert mine() == [["**you**", "ship it"]], "taken up mid-turn: the person's words"


def _now(**back) -> str:
    return (datetime.now(timezone.utc) - hub_mod.timedelta(**back)).isoformat(timespec="milliseconds")


@pytest.mark.parametrize("ids, shows, desc", [
    (False, "turn", "a session's turn: in place, its time for sending"),
    (True, "turn", "the coordinator's turn, each message saying its id (#429)"),
    (False, "enqueue", "held by Claude Code: sending still"),
    (False, "earlier", "the same words said before it was sent don't stand in for it"),
    (False, "stale", "never shown by the transcript: let go after PASSED_HOLD"),
])
def test_a_message_passed_on_stays_until_the_transcript_shows_it(hub, store, sid, projects, ids, shows, desc):
    """#429: passed on (delivered), it shows as sending until Claude Code has written it to the
    transcript, never gone in between; then as the person's words, with their time."""
    path = projects / "projects" / "demo" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")

    def write(*recs):
        with path.open("a") as f:
            f.writelines(json.dumps(r) + "\n" for r in recs)

    def mine():
        return [md.split("\n\n", 1) for who, md in hub.conversation(sid) if who == "you"]

    store.queue(sid, "ship it")
    store.dispatch(sid)
    claimed = store.claim(sid)
    store.confirm(claimed)
    assert mine() == [["**you · sending**", "ship it"]], f"{desc}: passed on, not yet written"
    turn = host_mod.format_turn(claimed, "doug", ids=ids)
    if shows == "turn":
        at = _now()
        write({"type": "user", "timestamp": at, "message": {"role": "user", "content": turn}})
        assert mine() == [[f"**you** · {at[11:16]}Z", "ship it"]], desc
    elif shows == "enqueue":
        write({"type": "queue-operation", "operation": "enqueue", "timestamp": _now(), "content": turn})
        assert mine() == [["**you · sending**", "ship it"]], desc
    elif shows == "earlier":
        write({"type": "user", "timestamp": _now(minutes=5), "message": {"role": "user", "content": turn}})
        assert [head for head, _ in mine()][-1] == "**you · sending**", desc
    else:
        store.db.execute("UPDATE messages SET delivered_at = ?", (_now(seconds=hub_mod.PASSED_HOLD + 1)[:19] + "+00:00",))
        assert mine() == [], desc


def test_usage_is_asked_every_five_minutes(hub, monkeypatch):
    now, groups = [1000.0], []
    monkeypatch.setattr(hub_mod.time, "time", lambda: now[0])
    hub.spawn = lambda work, group: groups.append(group)
    for at in (1000.0, 1001.0, 1030.0, 1001.0 + plan_usage.EVERY):   # the first tick only sets the clock
        now[0] = at
        hub.fetch_usage()
    assert groups == ["usage", "usage"]


def queues(store, sid):
    store.db.execute("UPDATE sessions SET code_version = ?", (PROTOCOL_VERSION,))   # on code that queues


@pytest.mark.parametrize("kind, mode, status, now, queued, sent, said, desc", [
    ("question", "queued", "live", False, ["yes"], [], "queued for Q1: Ctrl+S or Send sends the session's queue",
     "queued, by default"),
    ("question", "queued", "dead", False, ["yes"], [], "queued for Q1, but the session isn't running: Ctrl+S "
     "relaunches it and sends its queue", "a dead session's queue waits"),
    ("question", "immediate", "live", False, [], ["yes"], "sent to Q1", "immediate mode sends at once"),
    (None, "queued", "live", False, ["yes"], [], "queued for the session: Ctrl+S or Send sends the session's queue",
     "a general message, to the session"),
    ("permission", "queued", "live", False, [], [], "denied P1, with your message", "a permission is denied, never queued"),
    ("question", "queued", "live", True, [], ["yes"], "sent to Q1", "Alt+S sends at once in queued mode (#124)"),
    ("question", "queued", "dead", True, [], ["yes"], "sent to Q1 (not running: delivered when it's relaunched)",
     "Alt+S to a dead session: it says the answer waits for a relaunch"),
    ("question", "immediate", "dead", False, [], ["yes"], "sent to Q1 (not running: delivered when it's relaunched)",
     "immediate mode to a dead session says the same"),
    ("question", "immediate", "live", True, [], ["yes"], "sent to Q1", "Alt+S in immediate mode is Ctrl+Enter"),
    ("permission", "queued", "live", True, [], [], "denied P1, with your message", "Alt+S on a permission denies too"),
])
def test_submit_queues_or_sends_by_the_sessions_mode(hub, store, sid, heard, monkeypatch, kind, mode, status, now,
                                                     queued, sent, said, desc):
    queues(store, sid)
    store.set_mode(sid, mode)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    ref = kind and store.post_item(sid, kind, "which db?")
    hub.refresh()
    done = hub.submit((sid, ref), "yes", now)
    assert done.ok, desc
    assert [m["body"] for m in store.drafts(sid)] == queued, desc
    assert [m["body"] for m in store.pending(sid)] == sent, desc
    assert [text for text, _ in told(done)] == [said], desc
    assert heard == [], f"{desc}: said to the surface that gave it, not broadcast"
    assert done.denied == (kind == "permission"), desc
    assert kind != "permission" or store.item(sid, ref)["status"] == "denied", desc


# (mode, what Alt+S answers and the earlier drafts' targets: "Q" a question, "T" another item,
# None the session; what's said after "sent to ...", desc)
@pytest.mark.parametrize("mode, to, earlier, said, desc", [
    ("queued", "Q", ["T"], ["1 answer still queued for demo: Ctrl+S or Send sends it"],
     "queued: another item's draft stays, said in the singular"),
    ("queued", "Q", ["T", None], ["2 answers still queued for demo: Ctrl+S or Send sends them"],
     "queued: two drafts, in the plural"),
    ("queued", "Q", ["Q", "T"], ["2 answers still queued for demo (1 for Q1, which this one has overtaken): "
                                 "Ctrl+S or Send sends them"], "queued: a draft for the same item is overtaken, and said"),
    ("queued", None, [None, "T"], ["2 answers still queued for demo (1 general, which this one has overtaken): "
                                   "Ctrl+S or Send sends them"], "queued: a general message overtakes a general draft"),
    ("queued", "Q", [], [], "queued: nothing else queued, nothing more to say"),
    ("immediate", "Q", ["T"], [], "immediate: as Ctrl+Enter, nothing more to say"),
])
def test_send_now_leaves_the_mode_and_the_rest_of_the_queue(hub, store, sid, heard, monkeypatch, mode, to, earlier,
                                                           said, desc):
    queues(store, sid)
    store.set_mode(sid, mode)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    refs = {"Q": store.post_item(sid, "question", "which db?"), "T": store.post_item(sid, "task", "build"), None: None}
    hub.refresh()
    for i, at in enumerate(earlier):
        store.queue(sid, f"earlier {i}", refs[at])
    done = hub.submit((sid, refs[to]), "now", now=True)
    assert [m["body"] for m in store.drafts(sid)] == [f"earlier {i}" for i in range(len(earlier))], desc
    assert [m["body"] for m in store.pending(sid)] == ["now"], desc
    assert store_mode(store.session(sid)) == mode, desc
    assert [text for text, _ in told(done)] == [f"sent to {refs[to] or 'the session'}", *said], desc


def test_a_permission_answered_meanwhile_is_not_submitted(hub, store, sid, heard):
    ref = store.post_item(sid, "permission", "Bash: rm -rf build")
    hub.asking = lambda target: True   # open as the box was submitted, answered by the time it lands
    store.answer_permission(sid, ref, "allow")
    done = hub.submit((sid, ref), "no")
    assert not done.ok and not done.denied
    assert told(done)[-1][1] == "warning"


@pytest.mark.parametrize("status, parked, queued, left, said, desc", [
    ("dead", False, ["a"], ["a"], "demo isn't running: Relaunch it first", "a dead session's queue stays queued (#62)"),
    ("dead", True, ["a"], ["a"], "demo isn't running: Unpark it first", "a parked one's says Unpark, not Relaunch (#218)"),
    ("dead", False, [], [], "nothing queued for that session", "a dead one with nothing queued: nothing to wake it for"),
    ("live", False, ["a"], [], "sent 1 to demo", "a live one's goes, as one message"),
])
def test_send_queue_leaves_a_dead_sessions_queue(hub, store, sid, heard, monkeypatch, status, parked, queued, left,
                                                 said, desc):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    store.set_parked(sid, parked)
    for body in queued:
        store.queue(sid, body)
    hub.refresh()
    done = hub.send_queue(sid)
    assert [m["body"] for m in store.drafts(sid)] == left, desc
    assert told(done)[-1][0] == said, desc


@pytest.mark.parametrize("now, what, acted, desc", [
    ("dead", "park", True, "still dead: parked at once"),
    ("dead", "end", True, "still dead: ended at once"),
    ("live", "park", False, "running again while the confirm sat open: left alone, and said so"),
])
def test_act_on_dead_checks_again(hub, store, sid, heard, monkeypatch, now, what, acted, desc):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: now)
    done = hub.act_on_dead(sid, what)
    assert done.ok == acted, desc
    s = store.session(sid)
    assert (s is None if what == "end" else bool(s["parked"])) == acted, desc
    assert bool(told(done)) != acted, desc


def test_a_command_on_a_session_that_has_gone_raises(hub, store, sid):
    store.end(sid)
    for command in (lambda: hub.toggle_mode(sid), lambda: hub.rename(sid, "x"), lambda: hub.act_on_dead(sid, "end")):
        with pytest.raises(SessionGone):
            command()


@pytest.mark.parametrize("kind, closed, after, desc", [
    ("question", True, "closed", "a question closes"),
    ("question", False, "answered", "and reopens as answered"),
    ("decision", True, "closed", "a decision closes"),
    ("decision", False, "seen", "and reopens as seen"),
])
def test_close_and_reopen(hub, store, sid, kind, closed, after, desc):
    decided = {"why": "over Postgres: local; undo: migrate"} if kind == "decision" else {}
    ref = store.post_item(sid, kind, "used SQLite", **decided)
    if not closed:   # closed first, to reopen
        hub.close(sid, ref, True)
    hub.close(sid, ref, closed)
    assert store.item(sid, ref)["status"] == after, desc


def refuse(store):
    raise RuntimeError("claude missing")


@pytest.mark.parametrize("take, start, started, setting, desc", [
    (False, None, False, "never", "declined: never offered again"),
    (None, None, False, "reset", "Later: offered at every start, sessions or not"),
    (True, refuse, False, None, "a start that fails is said, and records nothing: offered again"),
    (True, lambda store: store.set_setting(tutorial.OFFER_KEY, "taken"), True, "taken", "taken: it starts"),
])
def test_the_tutorial_offer_answered(hub, store, heard, monkeypatch, take, start, started, setting, desc):
    if start:
        monkeypatch.setattr(tutorial, "start", start)
    monkeypatch.setattr(whatsnew, "FEATURES", (whatsnew.Feature("f", whatsnew.UNRELEASED, whatsnew.ADVANCED, "n"),))
    done = hub.answer_offer(take)
    assert done.ok == started, desc
    assert store.setting(tutorial.OFFER_KEY) == setting, desc
    assert store.tour_seen() == ({"f": "skipped"} if setting == "never" else {}), desc
    assert (len(told(done)), heard) == (0 if started else 1, []), f"{desc}: the tour itself says what's next"


@pytest.mark.parametrize("command, said, desc", [
    (lambda hub, sid: hub.rename(sid, "x"), [("renamed to x", "information")], "a rename"),
    (lambda hub, sid: hub.ask(sid, "park"), [("asked the session to park", "information")], "Park asked"),
    (lambda hub, sid: (hub.store.queue(sid, "a"), hub.toggle_mode(sid))[1],
     [("demo: answers now send as you submit them", "information"),
      ("1 answer(s) still queued for demo: Ctrl+S or Send sends them", "information")], "both of a mode's notices"),
    (lambda hub, sid: hub.host_command(sid, "interrupt"), [("interrupting", "information")], "a host command"),
    (lambda hub, sid: hub.send_all(), [("nothing queued", "information")], "Send all with nothing queued"),
])
def test_a_commands_notices_go_to_its_surface_alone(hub, sid, heard, command, said, desc):
    hub.refresh()
    assert (told(command(hub, sid)), heard) == (said, []), desc


@pytest.mark.parametrize("gone, raised, desc", [
    ("item", KeyError, "an item that isn't there"),
    ("session", SessionGone, "a session that has ended"),
])
def test_close_by_id_of_what_isnt_there(hub, store, sid, gone, raised, desc):
    if gone == "session":
        ref = store.post_item(sid, "question", "which db?")
        store.end(sid)
    else:
        ref = "Q9"
    with pytest.raises(raised):
        hub.close(sid, ref, True)


@pytest.mark.parametrize("helper, desc", [
    (lambda hub, sid: hub.shown_status(sid), "the status shown"),
    (lambda hub, sid: hub.busy(sid), "busy"),
    (lambda hub, sid: hub.stale(sid), "stale"),
    (lambda hub, sid: hub.sends_now(sid), "sends now"),
])
def test_the_status_helpers_read_the_listed_row_by_id(hub, store, sid, monkeypatch, helper, desc):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    hub.refresh()
    reads = []
    monkeypatch.setattr(store, "session", lambda sid: reads.append(sid))
    helper(hub, sid)
    assert reads == [], f"{desc}: painted every tick, so from the refresh's rows, not the store"


@pytest.mark.parametrize("protocol, mcp, started, status, stale, desc", [
    ("now", None, None, "live", False, "current protocol, no MCP code recorded: as before #378"),
    ("old", None, None, "live", True, "an older protocol, no MCP code recorded: as before #378"),
    ("now", "own", "before", "live", False, "its MCP server on the hub's code"),
    ("now", "other", "before", "live", True, "on other code from before the hub started: a pull since"),
    ("now", "other", "after", "live", False, "on other code started since: the hub is behind, so no loop"),
    ("now", "other", "before", "starting", True, "still starting: flagged, but Relaunch all leaves it"),
    ("now", "other", "before", "dead", False, "not running: Available, relaunched as ever"),
    ("relaunched", "other", "before", "live", False, "relaunched, its new MCP server never stamped: protocol alone"),
])
def test_stale_session_info_and_relaunch_all_agree(hub, store, sid, monkeypatch, protocol, mcp, started, status,
                                                   stale, desc):
    """#378: ⟳ (stale), session info's MCP flag and Relaunch all go by one notion of older code,
    and Relaunch all stops a running one on it, to be started again on the new code."""
    from claude_wheelhouse import fingerprint
    when = {"before": "2000-01-01T00:00:00+00:00", "after": "2999-01-01T00:00:00+00:00"}.get(started)
    store.db.execute("UPDATE sessions SET code_version = ?, mcp_code = ?, mcp_started_at = ?, claude_pid = 1, "
                     "claude_start = 1 WHERE id = ?", (PROTOCOL_VERSION if protocol == "now" else 1,
                     fingerprint.code() if mcp == "own" else mcp, when, sid))
    if protocol == "relaunched":   # a new process takes it: the last run's MCP stamp goes
        store.register(sid, 1, 1, "boot")
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    stopped = []
    monkeypatch.setattr(Hub, "stop_process", staticmethod(lambda s: stopped.append(s["id"]) or True))
    monkeypatch.setattr(hub, "relaunch", lambda sid, may_tab=True: hub_mod.Done())
    hub.refresh()
    assert hub.stale(sid) is stale, desc
    if protocol != "relaunched" and mcp:
        assert hub.session_info(sid)["mcp_stale"] is (mcp == "other" and started == "before"), f"{desc}: session info"
    behind = stale and status == "live"
    hub.contexts[sid] = SimpleNamespace(ready=True, snap=SimpleNamespace(stop="end_turn", last_at=1000.0))   # idle
    assert (sid in hub.relaunchable()) is (behind or status == "dead"), f"{desc}: Relaunch all offers it"
    hub.relaunch_all([sid])
    assert stopped == ([sid] if behind else []), f"{desc}: Relaunch all stops it to start it again"
    hub.relaunch_all([sid])
    assert len(stopped) == behind, f"{desc}: once, not again while its relaunch is under way"


@pytest.mark.parametrize("steps, stopped_after, waits, desc", [
    (["press"], ["press"], False, "idle: stopped at once"),
    (["busy", "press", "tick"], [], True, "mid-turn: waits, not stopped"),
    (["busy", "press", "idle", "tick"], ["tick"], False, "mid-turn: stopped once its turn ends"),
    (["busy", "press", "press", "idle", "tick", "tick"], ["tick"], False, "pressed twice: one wait, one stop"),
    (["busy", "press", "park", "idle", "tick"], [], False, "parked meanwhile: let go"),
    (["busy", "press", "compact", "idle", "tick"], [], False, "a compaction took it meanwhile: let go"),
    (["busy", "press", "caught_up", "idle", "tick"], [], False, "on current code meanwhile: let go"),
    (["busy", "press", "ended", "idle", "tick"], [], False, "ended meanwhile: let go"),
    (["sent", "press", "tick"], [], True, "a tab sent something since its last response, no task item: waits"),
    (["busy", "press", "tick"], [], True, "a tab stopped for a tool (a permission prompt), no task item: waits"),
    (["task", "press"], ["press"], False, "idle with a task item stuck running: stopped at once, not held"),
    (["sdk_busy", "task", "press", "tick"], [], True, "a host whose activity isn't resting: waits"),
    (["sdk_idle", "task", "press"], ["press"], False, "an idle host with a task item stuck running: stopped at once"),
    (["shell", "busy", "press", "tick"], [], True, "a host's session out in a shell tab, mid-turn: waits"),
    (["shell", "press"], ["press"], False, "a host's session out in a shell tab, idle: stopped at once"),
    (["unread", "press", "tick"], [], False, "its transcript can't be read: let go, said as a warning"),
    (["unfollowed", "press", "tick"], [], True, "its transcript not read yet: waits"),
])
def test_relaunch_all_waits_for_a_mid_turn_sessions_turn(hub, store, sid, monkeypatch, steps, stopped_after, waits,
                                                         desc):
    """#378, Q295: Relaunch all stops an idle running session on older code at once, and a
    mid-turn one (busy) once its turn ends, unless it is let go first."""
    from claude_wheelhouse import fingerprint
    store.db.execute("UPDATE sessions SET code_version = ?, mcp_code = 'other', mcp_started_at = ?, claude_pid = 1, "
                     "claude_start = 1 WHERE id = ?", (PROTOCOL_VERSION, "2000-01-01T00:00:00+00:00", sid))
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    snap = SimpleNamespace(stop="end_turn", last_at=1000.0)   # the transcript as the hub reads it
    hub.contexts[sid] = SimpleNamespace(ready=True, snap=snap)
    stopped, at, said = [], [], []
    hub.listen(lambda e: said.append(e.text))
    monkeypatch.setattr(Hub, "stop_process", staticmethod(lambda s: stopped.append(s["id"]) or True))
    hub.refresh()
    for step in steps:
        if step in ("busy", "idle"):
            snap.stop = "tool_use" if step == "busy" else "end_turn"
        elif step == "sent":
            monkeypatch.setattr(store, "heard_at", lambda sid, notices=True: "2999-01-01T00:00:00+00:00")
        elif step == "task":
            store.post_item(sid, "task", "build", status="running")
            hub.refresh()
            assert hub.listed(sid)["running"] == 1, f"{desc}: the task item counts as running"
        elif step.startswith("sdk_"):
            store.db.execute("UPDATE sessions SET runner = 'sdk', activity = ? WHERE id = ?",
                             ("waiting on P1" if step == "sdk_busy" else "idle", sid))
            hub.refresh()
        elif step == "shell":   # its activity says only that: the transcript tells its turn
            store.db.execute("UPDATE sessions SET runner = 'sdk', activity = 'in a shell tab' WHERE id = ?", (sid,))
            store.set_shell(sid, "tab")
            hub.refresh()
        elif step == "unread":
            hub.contexts[sid] = SimpleNamespace(ready=False, error="couldn't read the transcript", snap=snap)
        elif step == "unfollowed":
            del hub.contexts[sid]
        elif step == "press":
            hub.relaunch_all([sid])
        elif step == "park":
            store.set_parked(sid, True)
        elif step == "compact":
            in_cycle(store, sid)
        elif step == "caught_up":
            store.mark_mcp(sid, 2, fingerprint.code())
        elif step == "ended":
            store.end(sid)
        elif step == "tick":
            hub.refresh()
            hub.finish_relaunches()
        at.extend([step] * (len(stopped) - len(at)))
    assert at == stopped_after, f"{desc}: stopped at {at}"
    assert (sid in hub.after_turn) is waits, f"{desc}: still waiting"
    assert any("transcript can't be read" in t for t in said) is ("unread" in steps), f"{desc}: said {said}"


# a subagent's own conversation (#69)

AGENT_RECS = [
    {"type": "user", "isSidechain": True, "timestamp": "2026-10-10T22:25:07Z",
     "message": {"content": "find the VAT rounding bug"}},
    {"type": "user", "isSidechain": True, "isMeta": True, "message": {"content": "<system-reminder>x</system-reminder>"}},
    {"type": "assistant", "isSidechain": True, "timestamp": "2026-10-10T22:25:30Z", "message": {"content": [
        {"type": "thinking", "thinking": "hmm"},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "grep -rn round"}}]}},
    {"type": "user", "isSidechain": True, "message": {"content": [{"type": "tool_result", "tool_use_id": "t1",
                                                                   "content": "invoice.py:12"}]}},
    {"type": "assistant", "isSidechain": True, "timestamp": "2026-10-10T22:26:00Z", "message": {"content": [
        {"type": "text", "text": "It rounds per line."}]}},
    {"type": "assistant", "isSidechain": True, "timestamp": "2026-10-10T22:26:10Z", "message": {"content": [
        {"type": "tool_use", "id": "t2", "name": "SubagentHandback", "input": {"message": "Fixed in invoice.py."}}]}},
]


def write_agent(tmp_path, sid, aid="a1", recs=AGENT_RECS):
    """A session's transcript in a fake projects folder, and a subagent's beside it."""
    folder = tmp_path / "projects/-home-u-repo"
    (folder / sid / "subagents").mkdir(parents=True, exist_ok=True)
    folder.joinpath(f"{sid}.jsonl").write_text("")
    path = folder / sid / "subagents" / f"agent-{aid}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return path


@pytest.fixture
def projects(tmp_path, monkeypatch):
    monkeypatch.setattr(transcript, "PROJECTS", tmp_path / "projects")
    return tmp_path


def agent_item(store, sid, aid="a1", title="find the bug"):
    store.track_agent(sid, aid, title, "A `general-purpose` subagent.", datetime.now(timezone.utc))
    return store.agent_links(sid)[aid][0]


@pytest.mark.parametrize("linked, written, shows, desc", [
    (True, True, ["head", "you", "tool", "claude", "claude"], "its prompt, tool calls, reply and result"),
    (True, False, ["head", "note"], "linked, but its file isn't there: said so"),
    (False, True, ["head", "note"], "an A item the session posted, tied to no subagent: said so"),
])
def test_a_subagent_items_conversation(hub, store, sid, projects, linked, written, shows, desc):
    ref = agent_item(store, sid) if linked else store.post_item(sid, "agent", "mine", status="running")
    if written:
        write_agent(projects, sid)
    blocks = hub.agent_conversation(sid, ref)
    assert [who for who, _ in blocks] == shows, desc
    if shows[1] == "you":
        mds = [md for _, md in blocks]
        assert mds[1].startswith("**prompt** · 22:25Z") and "find the VAT rounding bug" in mds[1]
        assert mds[2] == "`⚙ Bash: grep -rn round`"
        assert mds[-1].endswith("Fixed in invoice.py."), "its handed-back result, whole"
    else:
        assert blocks[1][1] == (transcript.NO_AGENT_FILE if linked else transcript.NO_AGENT_LINK), desc


def test_only_a_subagent_item_has_its_conversation(hub, store, sid):
    q = store.post_item(sid, "question", "which db?")
    assert (hub.agent_conversation(sid, q), hub.agent_conversation(sid, "A9")) == (None, None)


def test_a_subagents_conversation_follows_it_live_and_two_at_most(hub, store, sid, projects):
    ref, other, third = (agent_item(store, sid, aid, aid) for aid in ("a1", "a2", "a3"))
    path = write_agent(projects, sid, recs=AGENT_RECS[:1])
    for aid in ("a2", "a3"):
        write_agent(projects, sid, aid)
    assert [who for who, _ in hub.agent_conversation(sid, ref)] == ["head", "you"]
    with open(path, "a") as f:
        f.write(json.dumps(AGENT_RECS[4]) + "\n")
    assert hub.agent_conversation(sid, ref)[-1][1].endswith("It rounds per line."), "read again once it changed"
    following = hub.agent_followers[(sid, ref)]
    for _ in range(2):   # a full screen on one while the inbox shows another, each tick
        hub.agent_conversation(sid, other)
        hub.agent_conversation(sid, ref)
    assert hub.agent_followers[(sid, ref)] is following and len(hub.agent_followers) == 2, \
        "two shown at once are each followed, not read afresh in turn"
    hub.agent_conversation(sid, third)
    assert list(hub.agent_followers) == [(sid, ref), (sid, third)], "a third stops following the one asked for longest ago"
    hub.unfollow_agent()
    assert hub.agent_followers == {}


@pytest.mark.parametrize("model, effort, stored, desc", [
    (None, None, ("claude-sonnet-5-5", "high"), "the defaults, stored on the session (Q50)"),
    ("claude-haiku-5-5", None, ("claude-haiku-5-5", "xhigh"), "a model alone takes its tier's effort (Q54)"),
    ("claude-opus-5-5", "max", ("claude-opus-5-5", "max"), "as chosen"),
])
@pytest.mark.usefixtures("sdk_on")
def test_a_new_session_stores_its_model_and_effort(hub, store, tmp_path, monkeypatch, model, effort, stored, desc):
    monkeypatch.setattr(launch, "open_session", lambda store, sid, may_tab=True: None)
    done = hub.new_session(str(tmp_path), "n", "", "", "sdk", model, effort)
    s = store.session(done.sid)
    assert (s["model"], s["effort"]) == stored, desc


@pytest.mark.parametrize("on, runner, ok, desc", [
    (False, "tab", True, "SDK mode off: a tab"),
    (False, "sdk", False, "nor a host, whoever asks: refused before anything is created"),
    (True, "sdk", True, "SDK mode on: a host"),
])
def test_sdk_mode_gates_a_new_hosted_session(store, tmp_path, monkeypatch, on, runner, ok, desc):
    opened = []
    monkeypatch.setattr(launch, "open_session", lambda store, sid, may_tab=True: opened.append(sid))
    done = Hub(store, sdk=on).new_session(str(tmp_path), "n", "", "", runner)
    assert done.ok is ok and len(store.sessions()) == len(opened) == int(ok), desc
    if ok:
        assert store.session(done.sid)["runner"] == runner, desc


@pytest.mark.usefixtures("sdk_on")
@pytest.mark.parametrize("runner, command, value, ok, column, said, desc", [
    ("sdk", "set_model", "claude-opus-5-5", True, "claude-opus-5-5", "demo: model Opus 5.5", "a hosted session's model"),
    ("sdk", "set_effort", "xhigh", True, "xhigh", "demo: effort xhigh", "its effort"),
    ("sdk", "set_effort", "high", False, "high", None, "already that: nothing done"),
    ("tab", "set_model", "claude-opus-5-5", False, "claude-sonnet-5-5", "demo runs in a tab: type /model there",
     "never a tab's (Q52): it changes its own"),
    ("tab", "set_effort", "low", False, "high", "demo runs in a tab: type /effort there", "nor its effort"),
    ("shell", "set_model", "claude-opus-5-5", True, "claude-opus-5-5",
     "demo: model Opus 5.5 when the wheelhouse takes it back from its shell tab, unless /model is typed there after this",
     "handed to a shell tab: stored, and said to apply on taking it back, not live"),
])
def test_model_and_effort_change_only_for_a_hosted_session(hub, store, tmp_path, runner, command, value, ok, column,
                                                             said, desc):
    sid = store.create_session(str(tmp_path), name="demo", runner="sdk" if runner == "shell" else runner,
                               model="claude-sonnet-5-5", effort="high")
    if runner == "shell":
        store.set_shell(sid, "tab")
    done = getattr(hub, command)(sid, value)
    assert done.ok == ok, desc
    assert store.session(sid)["model" if command == "set_model" else "effort"] == column, desc
    assert [e.text for e in done.notices] == ([said] if said else []), desc


@pytest.mark.parametrize("command, value", [("set_model", "claude-opus-5-5"), ("set_effort", "xhigh")])
def test_a_hosts_model_and_effort_stay_as_set_out_of_sdk_mode(store, tmp_path, command, value):
    sid = store.create_session(str(tmp_path), name="demo", runner="sdk", model="claude-sonnet-5-5", effort="high")
    done = getattr(Hub(store, sdk=False), command)(sid, value)
    assert not done.ok and (store.session(sid)["model"], store.session(sid)["effort"]) == ("claude-sonnet-5-5", "high")
    assert [e.text for e in done.notices] == [f"demo's {command.removeprefix('set_')} can't be changed here"]


@pytest.mark.parametrize("on, hosted", [(True, True), (False, False)])
def test_the_slider_is_sdk_modes(store, tmp_path, monkeypatch, on, hosted):
    """A running host's session out of SDK mode: no slider (hosted False), its settings still shown."""
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: "live")
    sid = store.create_session(str(tmp_path), runner="sdk", model="claude-opus-5-5", effort="high")
    hub = Hub(store, sdk=on)
    hub.refresh()
    got = hub.model_state(hub.row(sid))
    assert (got["model"], got["effort"], got["effort_live"]) == ("claude-opus-5-5", "high", hosted)


@pytest.mark.usefixtures("sdk_on")
@pytest.mark.parametrize("runner, status, shell, columns, applied, state, desc", [
    ("sdk", "live", None, ("claude-opus-5-5", "high"), ("claude-opus-5-5", "high"),
     ("claude-opus-5-5", "high", None, True), "applied: nothing pending"),
    ("sdk", "live", None, ("claude-opus-5-5", "xhigh"), ("claude-opus-5-5", "high"),
     ("claude-opus-5-5", "xhigh", "applying", True), "its host has yet to apply the change"),
    ("sdk", "live", None, ("claude-opus-5-5", "xhigh"), (None, None),
     ("claude-opus-5-5", "xhigh", "on relaunch", True), "a host on older code never will"),
    ("sdk", "live", None, (None, None), ("claude-opus-5-5", "medium"),
     ("claude-opus-5-5", "medium", None, True), "no columns (from before): what its host confirmed"),
    ("sdk", "dead", None, ("claude-opus-5-5", "xhigh"), ("claude-opus-5-5", "high"),
     ("claude-opus-5-5", "xhigh", None, False), "dead: it launches with the columns, nothing pending"),
    ("sdk", "live", "tab", ("claude-opus-5-5", "xhigh"), ("claude-opus-5-5", "high"),
     ("claude-opus-5-5", "xhigh", None, False), "handed to a shell tab: no live change"),
    ("tab", "live", None, (None, None), (None, None), (None, None, None, False),
     "a tab with no columns: the stats pane reads its transcript"),
])
def test_model_state(hub, store, tmp_path, monkeypatch, runner, status, shell, columns, applied, state, desc):
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: status)
    sid = store.create_session(str(tmp_path), runner=runner, model=columns[0], effort=columns[1])
    store.set_applied(sid, *applied)
    store.set_shell(sid, shell)
    hub.refresh()
    got = hub.model_state(hub.row(sid))
    assert (got["model"], got["effort"], got["pending"], got["effort_live"]) == state, desc


@pytest.mark.parametrize("runner_, shell, status, tokens, offered, desc", [
    ("sdk", None, "live", 160_000, True, "a running host past 150k: offered"),
    ("sdk", None, "live", 150_000, False, "at the line, not past it"),
    ("sdk", None, "live", None, False, "no size recorded yet"),
    ("sdk", "tab", "live", 160_000, False, "handed to a shell tab: nothing to ask"),
    ("sdk", None, "dead", 160_000, False, "dead: Relaunch is Restore, no host to compact"),
    ("tab", None, "live", 160_000, False, "a tab: no Compact command"),
])
def test_compact_first_is_offered(sdk_on, hub, store, sid, monkeypatch, runner_, shell, status, tokens, offered, desc):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    store.set_runner(sid, runner_)
    store.set_shell(sid, shell)
    store.db.execute("UPDATE sessions SET context_tokens = ?", (tokens,))
    hub.refresh()
    assert hub.compact_first(sid) is offered, desc


def compacting(hub, store, sid, monkeypatch, alive):
    """A Relaunch compacting first, under way: (the pids killed, the opens)."""
    host(store, sid)
    killed, opened = [], []
    monkeypatch.setattr(hub_mod.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: pid in alive)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live" if s["claude_pid"] in alive else "dead")
    monkeypatch.setattr(launch, "open_session", lambda store, sid, may_tab=True: opened.append(sid))
    store.set_context(sid, 220_000, 1_000_000)
    hub.refresh()
    done = hub.compact_then_relaunch(sid, (4242, 1))
    assert done.ok and told(done) == [("relaunching demo: compacting first (it's asked what to keep)",
                                        "information")]
    return killed, opened


def compacted_to(store, sid, tokens, activity):
    """The host records a context since Compact was asked for, and an activity line."""
    store.set_context(sid, tokens, 1_000_000)
    store.set_activity(sid, activity)
    if (c := store.compaction(sid)) is not None and c["state"] == "requested":   # the host ends its cycle
        store.move_compaction(sid, c["id"], "completed")


@pytest.mark.parametrize("then, stopped, said, desc", [
    (lambda st, sid: compacted_to(st, sid, 40_000, host_mod.COMPACTED + " 220k → 40k tokens"), True,
     "stopping its host", "compacted: its host is stopped"),
    (lambda st, sid: compacted_to(st, sid, 40_000, "idle"), True, "stopping its host",
     "compacted, then a turn queued behind /compact ended: the line says idle, the context says compacted"),
    (lambda st, sid: compacted_to(st, sid, 40_000, "running Bash: ls"), False, None,
     "compacted, with a turn queued behind it running: it waits for that turn"),
    (lambda st, sid: compacted_to(st, sid, 230_000, "idle"), False, None,
     "a turn ended, not compacted: it waits"),
    (lambda st, sid: st.set_activity(sid, "idle · compacted 300k → 40k tokens"), False, None,
     "a compaction from before Relaunch: its line isn't this one's"),
    (lambda st, sid: st.set_activity(sid, "thinking"), False, None, "still collecting notes: it waits"),
    (lambda st, sid: st.set_activity(sid, "interrupted"), False, "Compact was interrupted",
     "interrupted: given up, and said so"),
    (lambda st, sid: st.move_compaction(sid, st.compaction(sid)["id"], "failed"), False, "its compaction failed",
     "the cycle failed: given up, and said so"),
    (lambda st, sid: (st.set_interrupted(sid), st.set_activity(sid, "error: error_during_execution")), False,
     "Compact was interrupted", "interrupted by an older wheelhouse, its line since written over: given up all the same"),
    ("timeout", False, "wasn't compacted within 30 minutes", "too long: given up, and said so"),
    ("late", False, "wasn't compacted within 30 minutes",
     "compacted, but only seen past the deadline: given up, never a restart hours later"),
    ("shell", False, "it was handed to a shell tab", "handed to a shell tab: given up, not 'relaunched'"),
    ("other", False, "its host was started again meanwhile", "another host took over: given up"),
])
def test_compact_then_relaunch(hub, store, sid, heard, monkeypatch, then, stopped, said, desc):
    alive = {4242, 5151}
    killed, opened = compacting(hub, store, sid, monkeypatch, alive)
    s = store.session(sid)
    assert (s["host_command"], s["activity"]) == ("compact", ""), f"{desc}: the activity line stays the host's"
    assert sid in hub.compacting and store.relaunches()[sid][2] is not None, f"{desc}: kept in the store"
    if then == "timeout":
        hub.relaunching[sid] = (0.0, (4242, 1))
    elif then == "late":
        compacted_to(store, sid, 40_000, "idle")
        hub.relaunching[sid] = (0.0, (4242, 1))
    elif then == "shell":
        store.set_shell(sid, "tab")
        store.db.execute("UPDATE sessions SET claude_pid = 5151")
    elif then == "other":
        store.db.execute("UPDATE sessions SET claude_pid = 5151")
    else:
        then(store, sid)
    hub.refresh()
    hub.finish_relaunches()
    assert killed == ([4242] if stopped else []), desc
    if said:
        assert any(said in text for text, _ in heard), f"{desc}: {heard}"
    assert not any("relaunched demo" == text for text, _ in heard), desc
    under_way = sid in hub.relaunching
    assert under_way == (stopped or not said), f"{desc}: given up only when said"
    assert (sid in hub.compacting) == (under_way and not stopped), f"{desc}: compacting until stopped"
    assert not opened, desc
    if stopped:
        assert store.session(sid)["host_command"] is None, f"{desc}: no Compact left for the new host"
        assert store.relaunches()[sid][2] is None, f"{desc}: now waiting for it to stop"


def test_a_compacting_relaunch_whose_host_died_is_relaunched(hub, store, sid, heard, monkeypatch):
    alive = {4242}
    killed, opened = compacting(hub, store, sid, monkeypatch, alive)
    alive.clear()
    for _ in range(2):   # let go of compacting, then started again as any stopped host
        hub.refresh()
        hub.finish_relaunches()
    assert (killed, opened) == ([], [sid])


def test_another_machines_compacting_relaunch_never_comes_back_as_a_tab(hub, store, sid, heard, monkeypatch):
    """Review 75: asked for by another machine, a Relaunch compacting first carries that on
    (store.relaunch_may_tab), so a host that dies just as it is to be stopped isn't
    brought back in a tab here, where nobody there sees it."""
    alive = {4242}
    killed, opened = compacting(hub, store, sid, monkeypatch, alive)
    hub.relaunch_under_way(sid, (4242, 1), asked=hub.compacting[sid], may_tab=False)   # as the daemon asks
    assert not store.relaunch_may_tab(sid)
    tabs = []
    monkeypatch.setattr(launch, "open_tab", lambda store, sid, notice=True: tabs.append(sid))
    monkeypatch.setattr(launch, "open_session", real_open_session)
    compacted_to(store, sid, 40_000, "idle")
    take = store.take_command
    monkeypatch.setattr(store, "take_command", lambda *a: alive.clear() or take(*a))   # it dies just then
    hub.refresh()
    hub.finish_relaunches()
    assert (killed, tabs) == ([], []), heard
    assert any("host has stopped: Relaunch it from the daemon's machine" in text for text, _ in heard), heard


@pytest.mark.parametrize("state, sent, desc", [
    (None, True, "no cycle: Compact is asked for, as the relaunch's"),
    ("requested", False, "Compact pressed, not yet taken: refused, never a second"),
    ("preparing", False, "its notes being written: refused"),
    ("compacting", False, "/compact running: refused"),
    ("completed", True, "the last cycle over: asked for"),
])
def test_compact_first_never_asks_twice(hub, store, sid, monkeypatch, state, sent, desc):
    host(store, sid)
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    if state:
        store.command(sid, "compact")
        store.take_command(sid)
        if state != "requested":
            store.move_compaction(sid, store.compaction(sid)["id"], state)
    hub.refresh()
    done = hub.compact_then_relaunch(sid, (4242, 1))
    assert done.ok == sent, desc
    assert (sid in hub.compacting) == sent, desc
    if sent:
        assert store.compaction(sid)["origin"] == "relaunch", desc
    else:
        assert "is busy compacting: relaunch once it's done" in done.notices[0].text, desc


def test_interrupt_cancels_compact_first_in_every_wheelhouse(store, sid, monkeypatch):
    """Interrupt cancels a Relaunch waiting on Compact, from the wheelhouse that began it
    or another (the daemon's); the one that began it lets it go quietly."""
    host(store, sid)
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    began, other = Hub(store), Hub(store)
    said = []
    began.listen(lambda e: said.append(e.text))
    began.refresh()
    assert began.compact_then_relaunch(sid, (4242, 1)).ok
    done = other.host_command(sid, "interrupt")
    assert any("cancelled" in text for text, _ in told(done)), told(done)
    assert store.relaunches() == {} and store.session(sid)["host_command"] == "interrupt"
    store.set_context(sid, 40_000, 1_000_000)   # compacted after all: still not relaunched
    store.set_activity(sid, "idle")
    began.refresh()
    began.finish_relaunches()
    assert sid not in began.relaunching and sid not in began.compacting and said == []


def test_a_compacting_relaunch_is_carried_on_by_a_hub_started_again(store, sid, monkeypatch):
    host(store, sid)
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    first = Hub(store)
    first.refresh()
    assert first.compact_then_relaunch(sid, (4242, 1)).ok
    again = Hub(store)
    assert sid in again.relaunching and sid in again.compacting


def test_a_shell_pressed_while_relaunching_compact_first_is_refused(hub, store, sid, monkeypatch):
    """#249: a Relaunch is an operation; Shell waits for it, and nothing is left for the new host."""
    from claude_wheelhouse.store import Busy
    alive = {4242}
    killed, _ = compacting(hub, store, sid, monkeypatch, alive)
    compacted_to(store, sid, 40_000, "idle")
    with pytest.raises(Busy, match="busy relaunching"):
        store.command(sid, "shell")
    hub.refresh()
    hub.finish_relaunches()
    assert killed == [4242] and store.session(sid)["host_command"] is None


@pytest.mark.parametrize("pending, left, desc", [
    ("interrupt", None, "an Interrupt pressed in the gap: not left to greet the new host as interrupted"),
    ("compact", None, "the Compact it asked for, untaken: not run again"),
])
def test_stopping_for_the_relaunch_clears_only_what_would_misgreet_the_new_host(hub, store, sid, monkeypatch,
                                                                                pending, left, desc):
    alive = {4242}
    killed, _ = compacting(hub, store, sid, monkeypatch, alive)
    compacted_to(store, sid, 40_000, "idle")
    store.db.execute("UPDATE sessions SET host_command = ?", (pending,))   # left in the gap, as by older code
    hub.refresh()
    hub.finish_relaunches()
    assert killed == [4242] and store.session(sid)["host_command"] == left, desc


@pytest.mark.parametrize("ran, state, desc", [
    (("claude-opus-5-5[1m]", "max"), ("claude-opus-5-5[1m]", "max"),
     "created on Sonnet, its transcript says Opus (a /model typed there): what runs"),
    ((None, None), ("claude-sonnet-5-5", "high"), "the transcript has nothing yet: its columns"),
])
def test_a_tabs_model_state_is_what_its_transcript_says(hub, store, tmp_path, monkeypatch, ran, state, desc):
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: "live")
    sid = store.create_session(str(tmp_path), runner="tab", model="claude-sonnet-5-5", effort="high")
    hub.refresh()
    if ran[0]:
        follower = transcript_usage.follower(sid)
        follower.ready = True
        follower.snap.model, follower.snap.requested, follower.snap.effort = "claude-opus-5-5", *ran
        hub.contexts[sid] = follower
    got = hub.model_state(hub.row(sid))
    assert (got["model"], got["effort"], got["pending"], got["effort_live"]) == (*state, None, False), desc


def ran_now(snap):
    """A turn begun now, as the snapshot's requested (or served) model and effort say."""
    for key, value in (("model", models.ran_as(snap.requested, snap.model)), ("effort", snap.effort)):
        if value:
            snap.asked[key] = (time.time(), value)


def ran_in(hub, sid, model, effort, served=None):
    """The hub reads the session's transcript, which shows it ran on model at effort (and
    was answered by served, where given)."""
    follower = transcript_usage.follower(sid)
    hub.contexts[sid] = follower
    follower.read = lambda now=None: True
    follower.ready = True
    follower.snap.model = served or (model or "").split("[")[0] or None
    follower.snap.requested, follower.snap.effort = model, effort
    ran_now(follower.snap)
    hub.post = lambda work: None
    hub.read_context(follower)


@pytest.mark.parametrize("runner_, shell, steps, columns, desc", [
    ("tab", None, [("claude-opus-5-5[1m]", "max")], ("claude-opus-5-5", "max"),
     "a tab's /model opus[1m] and /effort max: stored as the pinned id a launch passes"),
    ("tab", None, [(None, None)], ("claude-sonnet-5-5", "high"), "nothing in the transcript yet: the columns stand"),
    ("tab", None, [("claude-legacy-4", "low")], ("claude-legacy-4", "low"), "an id off the table: kept as it ran"),
    ("tab", None, [(None, "high", "claude-opus-5-5-20261001")], ("claude-opus-5-5", "high"),
     "no requested model: the dated id that answered, as the table's pinned id"),
    ("tab", None, [(None, "high", "claude-legacy-4-20250101")], ("claude-sonnet-5-5", "high"),
     "no requested model, and one off the table answered: nothing to launch with, not copied"),
    ("sdk", None, [("claude-opus-5-5", "max")], ("claude-sonnet-5-5", "high"),
     "a hosted session: its host applies the columns, nothing copied"),
    ("sdk", "tab", [("claude-opus-5-5", "low")], ("claude-sonnet-5-5", "high"),
     "in a shell tab: its turns run what the wheelhouse chose, only a /model or /effort typed is carried"),
])
def test_a_tabs_model_and_effort_are_copied_back(hub, store, tmp_path, monkeypatch, runner_, shell, steps, columns, desc):
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: "live")
    sid = store.create_session(str(tmp_path), runner=runner_, model="claude-sonnet-5-5", effort="high")
    if shell:
        store.set_shell(sid, shell)
    hub.refresh()
    for step in steps:
        ran_in(hub, sid, *step)
    s = store.session(sid)
    assert (s["model"], s["effort"]) == columns, desc


@pytest.mark.usefixtures("sdk_on")
def test_a_choice_made_during_a_shell_tab_is_not_undone_by_the_hub(hub, store, tmp_path, monkeypatch):
    """The review's repro: hosted on Opus, Sonnet chosen, the shell tab launched on Sonnet,
    Haiku chosen while it runs; the tab's first turn, on Sonnet, leaves Haiku standing."""
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: "live")
    sid = store.create_session(str(tmp_path), runner="sdk", model="claude-opus-5-5", effort="high")
    hub.refresh()
    ran_in(hub, sid, "claude-opus-5-5", "high")   # hosted, a turn run
    hub.set_model(sid, "claude-sonnet-5-5")
    store.set_shell(sid, "tab")
    hub.refresh()
    ran_in(hub, sid, "claude-opus-5-5", "high")   # the tab launched on Sonnet, no turn yet
    assert hub.set_model(sid, "claude-haiku-5-5").ok
    ran_in(hub, sid, "claude-sonnet-5-5", "high")   # the tab's first turn
    assert store.session(sid)["model"] == "claude-haiku-5-5"


@pytest.mark.usefixtures("sdk_on")   # Model and the effort slider are SDK mode's alone
@pytest.mark.parametrize("what, value, typed", [
    ("model", "claude-opus-5-5", "claude-sonnet-5-5"),
    ("effort", "high", "low"),
])
def test_rechoosing_what_a_session_has_is_still_a_choice(hub, store, tmp_path, what, value, typed):
    """Round 66, nit 4: chosen in the wheelhouse again, unchanged, it is dated now, so a /model
    or /effort typed in its shell tab before that doesn't override it."""
    sid = store.create_session(str(tmp_path), runner="sdk", model="claude-opus-5-5", effort="high")
    store.db.execute(f"UPDATE sessions SET {what}_chosen_at = ? WHERE id = ?",
                     (datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat(), sid))
    assert not (hub.set_model if what == "model" else hub.set_effort)(sid, value).ok, "it's that already"
    assert not store.carry(sid, what, typed, time.time() - 60), f"a /{what} typed before the re-choice gives way"
    assert store.session(sid)[what] == value


@pytest.mark.parametrize("locked, desc", [
    (0, "a tab that has exited: its transcript read once more, for what it wrote in its last second"),
    (1, "the database locked as the hub copies back: the next tick reads, and copies, again"),
])
def test_a_tabs_last_model_is_copied_back_after_it_exits(hub, store, tmp_path, monkeypatch, locked, desc):
    status = {"now": "live"}
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: status["now"])
    sid = store.create_session(str(tmp_path), runner="tab", model="claude-sonnet-5-5", effort="high")
    follower = transcript_usage.follower(sid)
    snap = follower.snap
    shown = iter([None, "claude-haiku-5-5"])
    follower.read = lambda now=None: (setattr(snap, "requested", next(shown, snap.requested)) or ran_now(snap)
                                      or setattr(follower, "ready", True) or True)
    hub.spawn = lambda work, group=None: work()
    hub.post = lambda work: None
    carry, fails = store.carry, iter([sqlite3.OperationalError("database is locked")] * locked)

    def flaky(*a, **k):
        if (e := next(fails, None)) is not None:
            raise e
        return carry(*a, **k)
    monkeypatch.setattr(store, "carry", flaky)
    hub.refresh()
    hub.read_contexts()   # live: nothing typed yet
    status["now"] = "dead"   # the /model and /exit land between two reads
    hub.refresh()
    for _ in range(3):
        hub.read_contexts()
    assert store.session(sid)["model"] == "claude-haiku-5-5", desc


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


@pytest.mark.parametrize("runner_, shell, desc", [
    ("tab", None, "a tab session"),
    ("sdk", "tab", "a hosted session out in its shell tab"),
])
def test_a_model_typed_while_a_turn_streams_is_carried(hub, store, tmp_path, monkeypatch, runner_, shell, desc):
    """Round 62, M4: a /model typed mid-turn, then /exit. The turn's later responses still
    ask for the old model, but count from when the turn began, before the /model."""
    monkeypatch.setattr(liveness, "status", lambda s, waking=False: "live")
    monkeypatch.setattr(transcript, "PROJECTS", tmp_path / "projects")
    sid = store.create_session(str(tmp_path), runner=runner_, model="claude-sonnet-5-5", effort="high")
    if shell:
        store.set_shell(sid, shell)
    folder = tmp_path / "projects" / "-repo"
    folder.mkdir(parents=True)
    t = time.time() + 1

    def response(mid, at):
        return {"type": "assistant", "timestamp": iso(at), "requestedModel": "claude-sonnet-5-5", "effort": "high",
                "message": {"id": mid, "model": "claude-sonnet-5-5", "usage": {"input_tokens": 5, "output_tokens": 1}}}
    recs = [{"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": "go"}}, response("m1", t + 1),
            {"type": "system", "subtype": "local_command", "timestamp": iso(t + 2), "commandRun": {"command": "model"},
             "content": "<local-command-stdout>Set model to `Haiku 5.5` for this session only</local-command-stdout>"},
            response("m2", t + 3)]
    (folder / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    follower = transcript_usage.follower(sid)
    hub.contexts[sid] = follower
    hub.post = lambda work: None
    hub.read_context(follower)
    assert store.session(sid)["model"] == "claude-haiku-5-5", desc


def test_a_copied_back_model_launches(store, tmp_path):
    """What copy_back stores is what a launch passes, and a pinned id the store accepts."""
    sid = store.create_session(str(tmp_path), runner="tab", model="claude-sonnet-5-5", effort="high")
    store.put_back(sid, {"model": "claude-sonnet-5-5"}, model=models.pinned("claude-opus-5-5[1m]"))
    argv = launch.claude_argv(store.session(sid), python="py", resume=True)
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5"
    store.set_model(sid, store.session(sid)["model"])


H, M = 3600, 60


def warm_hub(hub, store, sid, snap, status="live"):
    """The hub's view of one tab session: its transcript read as snap, its liveness status."""
    from types import SimpleNamespace
    store.mark_version(sid)
    hub.refresh()
    hub.statuses[sid] = status
    hub.contexts[sid] = SimpleNamespace(ready=True, snap=snap)


def notices(store, sid):
    return [m["body"] for m in store.pending(sid) if m["kind"] == "notice"]


@pytest.mark.parametrize("state, sent, desc", [
    ({}, True, "big, quiet 55 minutes, waiting on an open question: kept warm"),
    ({"since": 49 * M}, False, "49 minutes: not yet"),
    ({"context": 150_000}, False, "at the line, not past it"),
    ({"status": "dead"}, False, "never to a dead session"),
    ({"parked": True}, False, "never to a parked one"),
    ({"stop": "tool_use"}, False, "never mid-turn"),
    ({"compacted": True}, False, "its last turn compacted: nothing to keep warm"),
    ({"waits": False}, False, "nothing waits on the person, nothing in doubt"),
    ({"hours": 0}, False, "0 hours: off"),
    ({"runner": "sdk"}, False, "an SDK session's host keeps its own"),
    ({"old code": True}, False, "a session on older code, which never records its word on an item"),
    ({"heard": "send"}, False, "the person's message since its last response: its turn may be starting"),
    ({"heard": "deliver"}, False, "an answer queued before it, delivered since: the same"),
    ({"heard": "dispatch"}, False, "an answer drafted before it, sent since and not yet delivered: the same"),
])
def test_a_tab_sessions_keepalive_is_sent_under_its_conditions(hub, store, sid, state, sent, desc):
    t0 = time.time()
    if state.get("waits", True):
        store.post_item(sid, "question", "which?")
    if state.get("parked"):
        store.set_parked(sid, True)
    if state.get("runner"):
        store.set_runner(sid, state["runner"])
    hub.keepalive_for = state.get("hours", 8) * H
    if state.get("heard") == "send":
        store.send(sid, "go on")
    elif state.get("heard") == "deliver":   # sent before the last response, delivered after it
        store.send(sid, "go on")
        store.db.execute("UPDATE messages SET created_at = '2000-01-01T00:00:00+00:00' WHERE session_id = ?", (sid,))
        store.take_pending(sid)
    elif state.get("heard") == "dispatch":   # drafted before the last response, sent and claimed after it
        store.queue(sid, "go on")
        store.db.execute("UPDATE messages SET created_at = '2000-01-01T00:00:00+00:00' WHERE session_id = ?", (sid,))
        store.dispatch(sid)
        store.claim(sid)
    if state.get("heard"):
        t0 = time.time() - 30   # the transcript's last response, before the message
    snap = transcript_usage.Snapshot(context=state.get("context", 200_000), last_at=t0, stop=state.get("stop", "end_turn"),
                          compactions=[transcript_usage.Compaction(t0, "manual", 300_000, 50_000)] if state.get("compacted") else [])
    warm_hub(hub, store, sid, snap, state.get("status", "live"))
    if state.get("old code"):
        store.db.execute("UPDATE sessions SET code_version = 10 WHERE id = ?", (sid,))
        hub.refresh()
        hub.statuses[sid] = "live"
    hub.keep_warm(t0 + state.get("since", 55 * M))
    assert notices(store, sid) == ([host_mod.KEEPALIVE_BODY] if sent else []), desc


def test_a_tab_sessions_keepalive_repeats_every_50_minutes_up_to_the_limit(hub, store, sid):
    """Each keepalive's own turn restarts the 50 minutes but not the quiet time; it is the
    check while an item is in doubt."""
    t0 = time.time()
    store.post_item(sid, "question", "which?")
    hub.keepalive_for = 2 * H
    snap = transcript_usage.Snapshot(context=200_000, last_at=t0, stop="end_turn")
    warm_hub(hub, store, sid, snap)
    sent_at = []
    for minute in range(0, 4 * 60):
        at = t0 + minute * M
        hub.keep_warm(at)
        if len(notices(store, sid)) > len(sent_at):
            sent_at.append(minute)
            snap.last_at = at + 5   # the session's "ok"
    assert sent_at == [50, 101], "50 minutes after each last response (the ok, 5 s on), until quiet 2 hours"


def test_a_tab_sessions_check_names_the_items_in_doubt(hub, store, sid, monkeypatch):
    t0 = time.time()
    monkeypatch.setattr(store, "in_doubt", lambda s, at=None: ["T1 waiting"])
    warm_hub(hub, store, sid, transcript_usage.Snapshot(context=200_000, last_at=t0, stop="end_turn"))
    hub.keep_warm(t0 + 55 * M)
    assert notices(store, sid) == [host_mod.keepalive_body(["T1 waiting"])]
    assert notices(store, sid)[0].startswith("Check: T1 waiting.")


def test_a_real_turn_restarts_the_quiet_time(hub, store, sid):
    t0 = time.time()
    store.post_item(sid, "question", "which?")
    hub.keepalive_for = 1 * H
    snap = transcript_usage.Snapshot(context=200_000, last_at=t0, stop="end_turn")
    warm_hub(hub, store, sid, snap)
    hub.keep_warm(t0 + 55 * M)
    snap.last_at = t0 + 56 * M   # the keepalive's ok
    hub.keep_warm(t0 + 57 * M)
    snap.last_at = t0 + 58 * M   # the person's own turn, after the keepalive's ended
    hub.keep_warm(t0 + 59 * M)
    hub.keep_warm(t0 + 113 * M)
    assert len(notices(store, sid)) == 2, "quiet again from 58 minutes: a second keepalive inside the hour"


def size_notice(n, window=None, tab=True):
    return hub_mod.context_notice(n, window, tab)


@pytest.mark.parametrize("steps, state, told_of, desc", [
    ([250_000], {}, [], "first sight at 250k: silent, already past it"),
    ([199_000, 201_000], {}, [size_notice(201_000)], "199k to 201k: told of 200k"),
    ([201_000, 299_000], {}, [], "201k to 299k: no new threshold"),
    ([299_000, 350_000], {}, [size_notice(350_000)], "299k to 350k: told of 300k"),
    ([210_000, 420_000, 430_000], {}, [size_notice(420_000)], "210k to 420k: told once, of the highest (400k)"),
    ([210_000, ("compact", 40_000), 205_000], {}, [size_notice(205_000)], "compacted to 40k, then 205k: told of 200k again"),
    ([210_000, 310_000, ("rewind", 250_000), 310_000], {}, [size_notice(310_000)], "a drop with no compaction (/rewind): 300k not told again"),
    ([210_000, 310_000, ("compact", 305_000), ("rewind", 250_000), 310_000], {}, [size_notice(310_000)],
     "a compaction left over 300k, then /rewind: still not told again"),
    ([210_000, 310_000, ("stale", 310_000), ("compact", 40_000), 205_000], {}, [size_notice(310_000), size_notice(205_000)],
     "a compaction read before its size (no response since): noted once the drop shows"),
    ([199_000, ("idle", 203_000), ("keepalive", 203_000)], {}, [], "the wheelhouse's own keepalive: no turn of its own"),
    ([199_000, ("idle", 203_000)], {}, [], "passed on a turn's last response: nothing while idle"),
    ([199_000, ("idle", 203_000), 206_000], {}, [size_notice(206_000)], "then told at the next turn's first tool call"),
    ([199_000, ("idle", 203_000)], {"runner": "sdk"}, [], "SDK: nothing while its host rests"),
    ([199_000, ("idle", 203_000), 206_000], {"runner": "sdk"}, [size_notice(206_000, tab=False)], "SDK: told once its host works again"),
    ([199_000, 214_400], {"max": 800_000}, [size_notice(214_400, 800_000)], "a window under 1M: named"),
    ([199_000, 214_400], {"max": 1_000_000}, [size_notice(214_400)], "a 1M window: not named"),
    ([199_000, 201_000], {"parked": True}, [], "parked: never told"),
    ([199_000, 201_000], {"operating": True}, [], "mid-operation: never told"),
    ([199_000, 201_000], {"status": "dead"}, [], "not live: never told"),
    ([199_000, 201_000], {"runner": "sdk"}, [size_notice(201_000, tab=False)], "an SDK session alike, told to request_compact"),
])
def test_a_session_is_told_its_context_size_at_each_threshold(hub, store, sid, steps, state, told_of, desc):
    """#350: at 200k and each 100k after, once per compaction cycle, seeded at first sight,
    and only mid-turn. A step is a size read mid-turn (a tool call), or (how, size): idle
    (its turn ended there), compact (a compaction, then that size) or rewind (a drop, no compaction)."""
    sdk = state.get("runner") == "sdk"
    if state.get("parked"):
        store.set_parked(sid, True)
    if sdk:
        store.set_runner(sid, "sdk")
    if state.get("operating"):
        store.command(sid, "compact")
    at = time.time() - 1000
    snap = transcript_usage.Snapshot(context=0, last_at=at, stop="tool_use", max=state.get("max"))
    warm_hub(hub, store, sid, snap, state.get("status", "live"))
    for step in steps:
        how, n = step if isinstance(step, tuple) else ("tool", step)
        at += 10   # the transcript's clock, well before now (a notice sent now is after it)
        if how == "stale":   # a compaction in the transcript, no response read since
            snap.compactions = [*snap.compactions, transcript_usage.Compaction(at, "manual", n, 0)]
        elif how == "compact" and not (snap.compactions and snap.compactions[-1].after == 0):
            snap.compactions = [*snap.compactions, transcript_usage.Compaction(at, "manual", snap.context, n)]
        if how == "keepalive":
            store.notice(sid, "Keepalive")
        elif how != "stale":
            snap.context, snap.last_at = n, at + 1
        snap.stop = "tool_use" if how in ("tool", "compact", "rewind") else "end_turn"
        if sdk:
            store.set_activity(sid, "idle" if how == "idle" else "running Bash")
            warm_hub(hub, store, sid, snap, state.get("status", "live"))
        hub.tell_context()
    assert [n for n in notices(store, sid) if n != "Keepalive"] == told_of, desc


def test_the_context_notice_reads_as_the_session_sees_it():
    assert hub_mod.context_notice(214_400, None) == ("Your context is now 214k tokens. If you're at a natural break, "
                                                     "compact with request_compact(keep); otherwise carry on and compact at the next one.")
    assert hub_mod.context_notice(299_600, 500_000).startswith("Your context is now 300k tokens of 500k.")
    assert "request_compact" not in hub_mod.context_notice(214_400, None, tab=True), "a tab can't call it: /compact"


@pytest.mark.parametrize("what, alive, killed, parked, gone, desc", [
    ("end", True, [4242], 0, True, "forced Forget on a running session: stopped first, then its row deleted"),
    ("park", True, [4242], 1, False, "forced Park: stopped, then parked"),
    ("end", False, [], 0, True, "Forget on one not running: nothing to stop"),
])
def test_force_stops_the_process_then_acts(hub, store, sid, monkeypatch, what, alive, killed, parked, gone, desc):
    store.db.execute("UPDATE sessions SET claude_pid = 4242, claude_start = 1, boot_id = 'b'")
    kills = []
    monkeypatch.setattr(liveness, "is_alive", lambda *a: alive and not kills)
    monkeypatch.setattr(hub_mod.os, "kill", lambda pid, sig: kills.append(pid))
    assert hub.force(sid, what).ok, desc
    assert kills == killed, desc
    s = store.session(sid)
    assert (s is None) is gone and (gone or s["parked"] == parked), desc


@pytest.mark.parametrize("start, verb, to, caption, confirm, desc", [
    ("active", "park", "parked", "Park", False, "Park asks an Active session: it writes its notes, parks and stops"),
    ("active", "end", "forgotten", "Stop & Forget", False, "Stop & Forget asks it: its end steps, then its row goes"),
    ("active", "relaunch", "active", "Relaunch", "busy", "Relaunch stops it and starts it again; asked first if busy"),
    ("available", "park", "parked", "Park", False, "Park on an Available session: parked at once"),
    ("available", "end", "forgotten", "Forget", True, "Forget on an Available session: deleted, once confirmed"),
    ("available", "relaunch", "active", "Relaunch", False, "Relaunch brings an Available session back"),
    ("parked", "end", "forgotten", "Forget", True, "Forget on a Parked session: deleted, once confirmed"),
    ("parked", "relaunch", "active", "Unpark", False, "Unpark is Relaunch, captioned so on a Parked session"),
])
def test_transitions(hub, store, sid, monkeypatch, start, verb, to, caption, confirm, desc):
    assert hub_mod.VERBS[(start, verb)] == (caption, confirm), desc
    store.db.execute("UPDATE sessions SET claude_pid = 4242, claude_start = 1, boot_id = 'b'")
    alive = {"now": start == "active"}

    def set_alive(now):
        return lambda *a, **kw: alive.update(now=now)
    monkeypatch.setattr(liveness, "is_alive", lambda *a: alive["now"])
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live" if alive["now"] else "dead")
    monkeypatch.setattr(hub_mod.os, "kill", set_alive(False))
    monkeypatch.setattr(launch, "open_session", set_alive(True))
    monkeypatch.setattr(launch, "restore_session", set_alive(True))
    store.set_parked(sid, start == "parked")
    hub.refresh()
    assert hub.state(sid) == start, desc
    if start == "active" and verb != "relaunch":
        assert hub.ask(sid, verb).ok and hub.pending(sid) == verb, desc
        store.end(sid) if verb == "end" else store.set_parked(sid, True)   # the session's own tool call...
        alive["now"] = False                                                # ...which stops it
    elif start == "active":
        assert hub.stop_host(sid, (4242, 1)).ok, desc
        hub.refresh()
        hub.finish_relaunches()
    elif verb == "relaunch":
        assert hub.relaunch(sid).ok, desc
    else:
        assert hub.act_on_dead(sid, verb).ok, desc
    if to == "forgotten":
        assert store.session(sid) is None, desc
    else:
        hub.refresh()
        assert hub.state(sid) == to, desc


@pytest.mark.parametrize("status, parked, want, desc", [
    ("live", 1, 0, "running and parked under the old rules: unparked, so it shows as Active"),
    ("dead", 1, 1, "dead and parked: stays Parked"),
    ("live", 0, 0, "running and not parked: untouched"),
])
def test_the_first_hub_unparks_running_parked_sessions_once(store, sid, monkeypatch, status, parked, want, desc):
    store.set_parked(sid, bool(parked))
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    Hub(store)
    assert store.session(sid)["parked"] == want, desc
    store.set_parked(sid, bool(parked))
    Hub(store)
    assert store.session(sid)["parked"] == parked, f"{desc}: once per database only"


# Fork (fork.py): a new session carrying on from a session's conversation

@pytest.fixture
def opened(monkeypatch):
    """The launches the hub makes, (how, sid, notice), none run."""
    calls = []
    for how in ("tab", "host"):
        monkeypatch.setattr(launch, f"open_{how}", lambda store, sid, notice=True, how=how: calls.append((how, sid, notice)))
    return calls


def forks(store, sid) -> list:
    return [s for s in store.sessions() if s["id"] != sid]


def parent_items(store, sid):
    store.post_item(sid, "task", "todo one")
    store.post_item(sid, "task", "running one", status="running")
    store.post_item(sid, "task", "blocked one", status="blocked")
    store.post_item(sid, "question", "which way?")


@pytest.mark.parametrize("refs, fork_refs, parent_told, desc", [
    ([], [], False, "nothing ticked: the fork starts with no items, the parent isn't told"),
    (["T1"], ["T1"], True, "a todo task moves"),
    (["T3", "Q1"], ["Q1", "T1"], True, "a blocked task and an open question move, numbered afresh there"),
    (["T1", "T1"], ["T1"], True, "a ref given twice moves once, not its stand-in after it"),
])
def test_fork(hub, store, sid, tmp_path, claude_home, opened, heard, refs, fork_refs, parent_told, desc):
    claude_home(sid, str(tmp_path))
    parent_items(store, sid)
    store.queue(sid, "left", "Q1")
    about = []
    hub.listen(lambda e: about.append(e.sid))
    done = hub.fork(sid, refs)
    [f] = forks(store, sid)
    new = f["id"]
    assert done.ok and (f["name"], f["cwd"], f["adopted"], f["runner"]) == ("demo (fork)", str(tmp_path), 1, "tab"), desc
    assert list(claude_home.projects.glob(f"*/{new}.jsonl")), f"{desc}: the transcript copied"
    assert opened == [("tab", new, False)], f"{desc}: launched, without JOINED_TEXT"
    assert sorted(i["ref"] for i in store.items(new)) == fork_refs, desc
    assert [m["kind"] for m in store.pending(new)] == ["notice"] and "a fork of demo" in store.pending(new)[0]["body"], desc
    told = [m["body"] for m in store.pending(sid)]
    assert bool(told) == parent_told, desc
    for old in dict.fromkeys(refs):
        stand_in = store.item(sid, old)
        assert stand_in["status"] in ("dropped", "closed") and stand_in["moved_to"].startswith("demo (fork) as "), desc
        assert f"{old} (its " in told[0], desc
    if "Q1" in refs:
        assert [m["body"] for m in store.thread(new, "Q1")] == ["left"], f"{desc}: its thread moves with it"
    assert store.post_item(sid, "task", "after") == "T4", f"{desc}: the parent's refs stay numbered"
    assert heard[-1][0].startswith("forked demo as demo (fork)"), desc
    assert about == [sid], f"{desc}: said with the parent's id, so its Fork button comes back (#107)"


@pytest.mark.parametrize("dirty, where, desc", [
    (False, "", "a clean worktree"),
    (True, "", "uncommitted changes: the fork is told it won't see them"),
    (False, "kept", "from a committed subdirectory: the same one in the new worktree"),
    (False, "untracked", "from a subdirectory with nothing committed: the new worktree's top, not a missing one"),
])
def test_fork_into_a_new_worktree(hub, store, worktree, claude_home, opened, dirty, where, desc):
    from conftest import git
    main, wt = worktree
    for sub in ("kept", "untracked"):
        (wt / sub).mkdir()
    (wt / "kept/f").write_text("x")
    git(wt, "add", "kept")
    git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "kept")
    (wt / "untracked/f").write_text("x")
    (wt / ".gitignore").write_text("untracked/\n.gitignore\n")   # ignored, so the tree stays clean
    if dirty:
        (wt / "wip.txt").write_text("wip")
    cwd = wt / where if where else wt
    sid = store.create_session(str(cwd), name="feat")
    claude_home(sid, str(cwd))
    plan = hub.fork_plan(sid)
    assert (plan.tree.linked, plan.tree.dirty, plan.branch) == (True, dirty, "feat/x-fork"), desc
    assert hub.fork(sid, [], plan.branch).ok, desc
    [f] = forks(store, sid)
    top = main.resolve() / ".worktrees" / "feat-x-fork"
    assert f["cwd"] == str(top / "kept" if where == "kept" else top), desc
    from claude_agent_sdk import project_key_for_directory
    assert list(claude_home.projects.glob(f"*/{f['id']}.jsonl"))[0].parent.name == project_key_for_directory(f["cwd"]), desc
    body = store.pending(f["id"])[0]["body"]
    assert "on a new branch, feat/x-fork" in body and ("regression" in body) == dirty, desc


@pytest.mark.parametrize("refs, branch, may_tab, said, desc", [
    (["T2"], None, True, "T2 can't move", "a running task stays"),
    (["Q9"], None, True, "Q9 can't move", "an item that isn't there"),
    ([], "x-fork", True, "isn't in a linked git worktree", "a new worktree outside one"),
    ([], None, False, "fork it from the daemon's machine", "a tab, for another machine"),
])
def test_fork_refused(hub, store, sid, tmp_path, claude_home, opened, refs, branch, may_tab, said, desc):
    claude_home(sid, str(tmp_path))
    parent_items(store, sid)
    done = hub.fork(sid, refs, branch, may_tab)
    assert not done.ok and said in done.notices[0].text, f"{desc}: {done.notices}"
    assert not forks(store, sid) and not opened, f"{desc}: nothing made"


@pytest.mark.parametrize("fails, said, desc", [
    ("no transcript", "has no conversation to fork yet", "never ran: nothing to copy"),
    ("branch taken", "there's a branch feat/x-fork already", "the branch named exists: refused at once"),
    ("place", "couldn't fork feat: no room", "the copy can't be put in the new worktree's folder"),
    ("parent forgotten", "couldn't fork feat", "the parent forgotten while the copy was made"),
    ("notice fails", "couldn't fork feat: no ink", "a notice failing: the moves go back with it, nothing lost"),
])
def test_a_fork_that_fails_leaves_nothing_behind(store, worktree, claude_home, opened, monkeypatch, fails, said, desc):
    from conftest import git
    main, wt = worktree
    sid = store.create_session(str(wt), name="feat")
    if fails != "no transcript":
        claude_home(sid, str(wt))
    if fails == "branch taken":
        git(main, "branch", "feat/x-fork")
    if fails == "place":
        monkeypatch.setattr(fork_mod, "place", lambda new, cwd: (_ for _ in ()).throw(OSError("no room")))
    if fails == "notice fails":
        monkeypatch.setattr(fork_mod, "opening", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no ink")))
    parent_items(store, sid)
    spawn = (lambda work, group: (store.end(sid), work())) if fails == "parent forgotten" else None
    hub = Hub(store, spawn=spawn)
    said_ = []
    hub.listen(lambda e: said_.append((e.text, e.sid)))
    done = hub.fork(sid, ["T1"], "feat/x-fork")
    texts = [n.text for n in done.notices] + [text for text, _ in said_]
    assert any(said in t for t in texts), f"{desc}: {texts}"
    assert all(about == sid for _, about in said_) and bool(said_) == (fails != "branch taken"), \
        f"{desc}: a failure on the worker said with the parent's id, so its Fork button comes back (#107)"
    assert not forks(store, sid) and not opened, f"{desc}: no row, no launch"
    assert sorted(p.stem for p in claude_home.projects.glob("*/*.jsonl")) == ([] if fails == "no transcript" else [sid]), \
        f"{desc}: no copy left"
    assert not (main / ".worktrees/feat-x-fork").exists(), f"{desc}: no worktree left"
    assert bool(git(main, "branch", "--list", "feat/x-fork")) == (fails == "branch taken"), f"{desc}: the branch as it was"
    if fails != "parent forgotten":
        assert store.item(sid, "T1")["status"] == "todo" and not store.item(sid, "T1")["moved_to"], f"{desc}: T1 stays"


@pytest.mark.parametrize("change, status, desc", [
    ("running", "running", "a todo task started meanwhile stays, said"),
    ("done", "done", "one finished meanwhile stays, said"),
])
def test_an_item_changed_while_forking_stays(store, sid, tmp_path, claude_home, opened, change, status, desc):
    claude_home(sid, str(tmp_path))
    parent_items(store, sid)
    hub = Hub(store, spawn=lambda work, group: (store.update_item(sid, "T1", status=change, declares=True), work()))
    heard_ = []
    hub.listen(lambda e: heard_.append((e.text, e.severity)))
    assert hub.fork(sid, ["T1", "Q1"]).ok, desc
    [f] = forks(store, sid)
    assert [i["ref"] for i in store.items(f["id"])] == ["Q1"], f"{desc}: only the question moved"
    assert store.item(sid, "T1")["status"] == status and not store.item(sid, "T1")["moved_to"], desc
    assert heard_[-1] == ("forked demo as demo (fork), 1 item(s) moved to it; T1 changed meanwhile, so stayed",
                          "warning"), desc


def test_the_slow_part_runs_on_a_worker(store, sid, tmp_path, claude_home, opened):
    """git worktree add and the transcript's copy never hold the hub's own thread up."""
    claude_home(sid, str(tmp_path))
    queued, posted = [], []
    hub = Hub(store, spawn=lambda work, group: queued.append((group, work)), post=posted.append)
    done = hub.fork(sid, [])
    assert done.ok and [g for g, _ in queued] == ["fork"] and not forks(store, sid), "said at once, nothing made yet"
    queued[0][1]()
    assert not forks(store, sid) and len(posted) == 1, "the copy made on the worker, the rest posted back"
    posted[0]()
    assert len(forks(store, sid)) == 1 and opened, "made and launched on the hub's thread"


@pytest.mark.parametrize("call, desc", [
    (lambda store, sid: store.update_item(sid, "T1", status="done", declares=True), "update_item"),
    (lambda store, sid: store.reply(sid, "Q1", "x", "open", by_session=True), "reply"),
])
def test_the_parent_cant_act_on_an_item_it_handed_over(hub, store, sid, tmp_path, claude_home, opened, call, desc):
    claude_home(sid, str(tmp_path))
    parent_items(store, sid)
    hub.fork(sid, ["T1", "Q1"])
    with pytest.raises(ValueError, match=r"moved to demo \(fork\) as (T1|Q1): it is no longer this session's"):
        call(store, sid)


@pytest.mark.parametrize("parent, sdk, how, runs, desc", [
    ("tab", False, "tab", "tab", "a tab's fork is a tab"),
    ("sdk", True, "host", "sdk", "a host's, in SDK mode, a host"),
    ("sdk", False, "tab", "tab", "a host's out of SDK mode a tab, as a restore would be"),
    ("tab", True, "tab", "tab", "a tab's stays a tab in SDK mode"),
])
def test_fork_runs_as_its_parent(store, sid, tmp_path, claude_home, opened, parent, sdk, how, runs, desc):
    store.set_runner(sid, parent)
    store.set_model(sid, "claude-opus-5-5")
    claude_home(sid, str(tmp_path))
    Hub(store, sdk=sdk).fork(sid, [])
    [f] = forks(store, sid)
    assert opened == [(how, f["id"], False)] and f["runner"] == runs, desc
    assert f["model"] == "claude-opus-5-5", f"{desc}: with the parent's model"


def test_a_fork_keeps_a_model_claude_code_no_longer_lists(store, sid, tmp_path, claude_home, opened):
    """#434: the parent's own model is taken for its fork, and chosen again for it, once the
    catalogue drops it; another session can't pick it."""
    store.set_model_catalogue(LIVE_MODELS)
    store.set_model(sid, "claude-opus-5-6")
    store.set_model_catalogue([e for e in LIVE_MODELS if e["resolvedModel"] != "claude-opus-5-6"])
    claude_home(sid, str(tmp_path))
    Hub(store, sdk=False).fork(sid, [])
    [f] = forks(store, sid)
    assert f["model"] == "claude-opus-5-6", "the fork runs on its parent's model"
    store.set_model(f["id"], "claude-opus-5-6")   # the Model action's "(now)": still taken
    with pytest.raises(ValueError, match="model must be one of"):
        store.create_session(str(tmp_path), model="claude-opus-5-6")


@pytest.mark.parametrize("model, effort, after, desc", [
    ("claude-haiku-5-5", "max", "high", "clamped to the nearest level below that the model offers"),
    ("claude-haiku-5-5", "medium", "medium", "one it offers: as it was"),
    ("claude-opus-5-6", "max", "max", "every level offered"),
])
def test_a_model_change_clamps_the_effort(store, tmp_path, model, effort, after, desc):
    store.set_model_catalogue(LIVE_MODELS)
    sid = store.create_session(str(tmp_path), runner="sdk", model="claude-sonnet-5-6", effort=effort)
    Hub(store, sdk=True).set_model(sid, model)
    assert (store.session(sid)["model"], store.session(sid)["effort"]) == (model, after), desc


def test_fork_plan_offers_open_questions_and_todo_and_blocked_tasks(hub, store, sid):
    for kind, status in [("task", "todo"), ("task", "running"), ("task", "blocked"), ("task", "done"),
                         ("question", "open"), ("question", "answered"), ("decision", None)]:
        kw = {"why": "x"} if kind == "decision" else {}
        store.post_item(sid, kind, f"{kind} {status}", status=status, **kw)
    plan = hub.fork_plan(sid)
    assert sorted((ref, status) for ref, _, status, _ in plan.items) == [("Q1", "open"), ("T1", "todo"), ("T3", "blocked")]
    assert (plan.name, plan.tree.linked, plan.branch) == ("demo (fork)", False, "")


@pytest.mark.parametrize("branch, desc", [
    ("feat/x-fork", "the branch's own worktree directory there already"),
    ("feat-x/fork", "a typed name that maps onto it (/ to -)"),
])
def test_fork_refuses_a_worktree_directory_already_there(store, worktree, claude_home, opened, branch, desc):
    from conftest import git
    main, wt = worktree
    (main / ".worktrees/feat-x-fork").mkdir()
    (main / ".worktrees/feat-x-fork/x").write_text("x")
    sid = store.create_session(str(wt), name="feat")
    claude_home(sid, str(wt))
    done = Hub(store).fork(sid, [], branch)
    assert not done.ok and "is there already" in done.notices[0].text, f"{desc}: {done.notices}"
    assert not git(main, "branch", "--list", branch) and not forks(store, sid), f"{desc}: no branch, no fork"


@pytest.mark.parametrize("delivered, left, said, desc", [
    (True, 1, "made, demo (fork)", "made: the log says so after what it made"),
    (False, 0, "dropped, the wheelhouse closing", "the owner closing before the hub's part: taken away, logged"),
])
def test_what_a_fork_makes_is_logged_and_never_left_unsaid(store, sid, tmp_path, claude_home, opened, delivered, left,
                                                           said, desc):
    claude_home(sid, str(tmp_path))
    hub = Hub(store, post=(lambda cb: cb()) if delivered else (lambda cb: False))
    events = []
    hub.listen(events.append)
    assert hub.fork(sid, []).ok, desc
    copies = [p for p in claude_home.projects.glob("*/*.jsonl") if p.stem != sid]
    assert len(copies) == left and len(forks(store, sid)) == left, desc
    log = (store.path.parent / "launch.log").read_text()
    assert "if no line for" in log and said in log, f"{desc}: {log}"
    if delivered:
        assert events[-1].sid == sid, f"{desc}: the announcement names the parent, whose Fork it ends (#107)"


@pytest.mark.parametrize("closing, desc", [
    ("hub", "the owner closing with forked queued but not run: taken away, and forked then does nothing"),
    ("client", "the app quitting (LocalClient.disconnect) does the same"),
])
def test_a_fork_waiting_for_the_hub_is_taken_away_when_its_owner_closes(store, worktree, claude_home, opened, closing,
                                                                       desc):
    from conftest import git
    from claude_wheelhouse.client import LocalClient
    main, wt = worktree
    sid = store.create_session(str(wt), name="feat")
    claude_home(sid, str(wt))
    queued = []
    owner = (Hub if closing == "hub" else LocalClient)(store, post=lambda cb: queued.append(cb) or True)
    assert owner.fork(sid, [], "feat/x-fork").ok and len(queued) == 1, desc
    owner.drop_pending_forks() if closing == "hub" else owner.disconnect()
    queued[0]()   # had it run after all
    assert not forks(store, sid) and not opened, desc
    assert [p.stem for p in claude_home.projects.glob("*/*.jsonl")] == [sid], f"{desc}: no copy left"
    assert not (main / ".worktrees/feat-x-fork").exists() and not git(main, "branch", "--list", "feat/x-fork"), desc
    assert "dropped, the wheelhouse closing" in (store.path.parent / "launch.log").read_text(), desc


def test_a_doc_is_read_again_only_once_its_file_changes(hub, store, sid, tmp_path, monkeypatch):
    doc = tmp_path / "plan.md"
    doc.write_text("# Plan\n")
    ref = store.post_doc(sid, "the plan", str(doc))
    reads = []
    real = os.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: (reads.append(p), real(p, *a, **k))[1])
    first = hub.document(sid, ref)
    assert (first["text"], first["gone"], first["path"]) == ("# Plan\n", None, str(doc))
    assert hub.document(sid, ref) == first and len(reads) == 1, "unchanged: not read again"
    doc.write_text("# Plan\n\nmore\n")
    assert hub.document(sid, ref)["text"].endswith("more\n") and len(reads) == 2, "changed: read again"
    doc.unlink()
    gone = hub.document(sid, ref)
    assert gone["gone"] == "gone" and gone["text"].endswith("more\n"), "gone: said, with the last text read"
    assert hub.document(sid, store.post_item(sid, "task", "x")) is None, "not a doc"


def test_a_long_doc_is_cut_at_the_cap(hub, store, sid, tmp_path, monkeypatch):
    monkeypatch.setattr("claude_wheelhouse.hub.DOC_CAP", 10)
    (tmp_path / "long.md").write_text("x" * 50)
    text = hub.document(sid, store.post_doc(sid, "long", str(tmp_path / "long.md")))["text"]
    assert text.startswith("x" * 10 + "\n") and "only the first" in text


def test_a_doc_swapped_for_a_fifo_is_never_opened(hub, store, sid, tmp_path):
    doc = tmp_path / "plan.md"
    doc.write_text("# Plan\n")
    ref = store.post_doc(sid, "the plan", str(doc))
    doc.unlink()
    os.mkfifo(doc)   # opened for reading, it would block until a writer came
    assert hub.document(sid, ref) == {"path": str(doc), "text": "", "stamp": "not a file", "gone": "not a file"}


@pytest.mark.parametrize("do, server, fanned, desc", [
    ("reconnect", "claude.ai Slack", ["b"], "a connector: every other running hosted session that has it"),
    ("signin", "claude.ai Slack", [], "a sign-in: this session alone, its link is its own"),
    ("reconnect", "github", [], "a local server: this session's alone"),
    ("check", "", [], "a fresh look"),
])
def test_mcp_press_goes_to_the_host_and_a_connector_reconnects_everywhere(hub, store, tmp_path, monkeypatch,
                                                                          do, server, fanned, desc):
    seen = [{"name": "claude.ai Slack", "status": "needs-auth", "kind": "claudeai-proxy"},
            {"name": "github", "status": "failed", "kind": "stdio"}]
    sids = {}
    for name, runner_, has in (("a", "sdk", True), ("b", "sdk", True), ("c", "tab", True), ("d", "sdk", False),
                               ("e", "sdk", True)):
        sids[name] = store.create_session(str(tmp_path), name=name, runner=runner_)
        if has:
            store.set_mcp_status(sids[name], seen)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "dead" if s["name"] == "e" else "live")
    hub.refresh()
    assert hub.mcp(sids["a"], do, server).ok, desc
    assert store.take_mcp_asks(sids["a"]) == [{"do": do, "server": server}], desc
    assert [n for n in "bcde" if store.take_mcp_asks(sids[n])] == fanned, desc


def test_mcp_press_on_a_session_not_hosted_says_so(hub, store, sid, monkeypatch):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    hub.refresh()
    done = hub.mcp(sid, "reconnect", "github")
    assert not done.ok and store.take_mcp_asks(sid) == []


def test_a_pasted_sign_in_address_is_never_served(store, sid):
    from claude_wheelhouse.daemon import Daemon
    store.ask_mcp(sid, "callback", "local-oauth", url="http://localhost/cb?code=SECRET")
    hub = Hub(store)
    hub.refresh()
    view = Daemon.session_view(SimpleNamespace(hub=hub), hub.listed(sid))
    assert "mcp_asks" not in view and "SECRET" not in json.dumps(view, default=str)


@pytest.mark.parametrize("parked, alt_s, said, desc", [
    (True, True, "unparking demo: 3 sent with it", "Alt+S on a parked session: unparked, the answer after the queue"),
    (False, True, "relaunching demo: 3 sent with it", "Alt+S on a dead one: relaunched, the same"),
    (True, False, "unparking demo: 2 sent with it", "Ctrl+S on a parked one: its queue alone"),
    (False, False, "relaunching demo: 2 sent with it", "Ctrl+S on a dead one: the same"),
])
def test_wake_and_send_makes_the_queue_its_first_prompt(hub, store, sid, monkeypatch, parked, alt_s, said, desc):
    """#221: the wheelhouse's resume notice first, then the person's words, each once, in the
    one turn the woken session's host types, and the queue emptied."""
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "dead")
    monkeypatch.setattr(launch, "restore_session", lambda st, i, **kw: st.notice(i, "RESUME CONTEXT"))
    store.set_parked(sid, parked)
    q = store.post_item(sid, "question", "which db?")
    store.queue(sid, "first", q)
    store.queue(sid, "second")
    hub.refresh()
    done = hub.wake_and_send(sid, q, "ship it" if alt_s else None)
    assert [t for t, _ in told(done)] == [said], desc
    assert store.drafts(sid) == [], f"{desc}: the queue emptied"
    assert store.session(sid)["parked"] == 0, f"{desc}: unparked"
    turn = host_mod.format_turn(store.claim(sid, mcp="with"), "doug")
    words = ["RESUME CONTEXT", "first", "second"] + (["ship it"] if alt_s else [])
    assert [turn.index(w) for w in words] == sorted(turn.index(w) for w in words), f"{desc}: in order, {turn}"
    assert all(turn.count(w) == 1 for w in words), f"{desc}: each once, {turn}"


def test_wake_and_send_that_fails_sends_nothing(hub, store, sid, monkeypatch):
    def refuse(*a, **kw):
        raise RuntimeError("already running")
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "dead")
    monkeypatch.setattr(launch, "restore_session", refuse)
    store.set_parked(sid, True)
    store.queue(sid, "first")
    hub.refresh()
    done = hub.wake_and_send(sid, None, "ship it")
    assert not done.ok
    assert [m["body"] for m in store.drafts(sid)] == ["first"], "the queue stays queued"
    assert store.pending(sid) == [], "nothing sent, the answer kept in the box"
    assert store.session(sid)["parked"] == 1


# the compaction cycle (#244)

def in_cycle(store, sid, state="preparing"):
    store.command(sid, "compact")
    store.take_command(sid)
    store.move_compaction(sid, store.compaction(sid)["id"], state)


@pytest.mark.parametrize("act, desc", [
    (lambda h, sid: h.host_command(sid, "compact"), "Compact again"),
    (lambda h, sid: h.ask(sid, "park"), "Park"),
    (lambda h, sid: h.ask(sid, "end"), "Stop & Forget, Let it know"),
    (lambda h, sid: h.force(sid, "park"), "Park now"),
    (lambda h, sid: h.unpark(sid), "Unpark"),
    (lambda h, sid: h.stop_host(sid, (4242, 1)), "Relaunch"),
    (lambda h, sid: h.compact_then_relaunch(sid, (4242, 1)), "Relaunch, compact first"),
])
def test_a_refused_action_is_said_as_one_warning(hub, store, sid, monkeypatch, act, desc):
    host(store, sid)
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    store.queue(sid, "queued before")
    in_cycle(store, sid)
    hub.refresh()
    done = act(hub, sid)
    assert not done.ok and done.notices[0].severity == "warning", desc
    assert "demo is busy compacting: " in done.notices[0].text and "or Interrupt to abort it." in \
        done.notices[0].text, desc
    assert len(store.drafts(sid)) == 1 and not store.pending(sid), f"{desc}: the queue as it was"


def test_interrupt_goes_and_just_stop_it_is_refused_during_a_cycle(hub, store, sid, monkeypatch):
    """Q245: Interrupt is the way out of an operation; Stop & Forget's "Just stop it" waits."""
    host(store, sid)
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    in_cycle(store, sid)
    hub.refresh()
    monkeypatch.setattr(Hub, "stop_process", staticmethod(lambda s: True))
    done = hub.force(sid, "end")
    assert not done.ok and "busy compacting: stop and forget once it's done" in done.notices[0].text
    assert store.session(sid) is not None, "Just stop it refused: the session stays"
    assert hub.host_command(sid, "interrupt").ok


def test_send_all_holds_a_compacting_sessions_queue_and_names_it(hub, store, sid, tmp_path, monkeypatch):
    """#383: Send all mid-compaction holds that session's queue, to go once its cycle ends."""
    other = store.create_session(str(tmp_path), name="other")
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    for s in (sid, other):
        store.queue(s, "go")
    in_cycle(store, sid)
    hub.refresh()
    done = hub.send_all()
    assert done.ok and [m["session_id"] for m in store.drafts()] == [sid] and store.held() == {sid}
    assert "demo is compacting: sent once it's done" in [n.text for n in done.notices], done.notices
    store.move_compaction(sid, store.compaction(sid)["id"], "completed")
    hub.refresh()
    assert not store.drafts() and store.pending(sid), "sent as the cycle ended"


@pytest.mark.parametrize("parked, desc", [
    (False, "relaunched (by hand, or after a crash, #381)"),
    (True, "parked as it stopped: held until unparked and running"),
])
def test_a_held_send_waits_out_a_host_that_stops_mid_cycle(hub, store, sid, monkeypatch, parked, desc):
    """#383 review: a session that stops mid-compaction (its cycle failed by the sweep) keeps
    what the person sent meanwhile held, never let go into its queue, and sends it once, as it
    runs again."""
    host(store, sid)
    life = {"now": "live"}
    monkeypatch.setattr(liveness, "status", lambda s, **kw: life["now"])
    in_cycle(store, sid)
    hub.refresh()
    assert hub.submit((sid, None), "use Postgres", now=True).ok, desc
    events = []
    hub.listen(events.append)
    life["now"] = "dead"
    if parked:
        store.set_parked(sid, True)
    for _ in range(2):
        hub.refresh()
    assert store.compaction(sid)["state"] == "failed", f"{desc}: the sweep ended the cycle"
    assert store.held() == {sid} and not store.pending(sid), f"{desc}: still held while it isn't running"
    if parked:
        store.set_parked(sid, False)
    life["now"] = "live"
    for _ in range(2):
        hub.refresh()
    assert [m["body"] for m in store.pending(sid)] == ["use Postgres"] and not store.drafts(sid), f"{desc}: sent once"
    assert [e.text for e in events] == ["sent 1 to demo: its compaction is over"], f"{desc}: {[e.text for e in events]}"


def test_a_held_send_is_read_after_a_notice_written_since(hub, store, sid, monkeypatch):
    """#383 review: held drafts go as new rows (send_last), so a notice the wheelhouse wrote after
    the hold (a resume's, a crash's) is claimed before the person's answer."""
    host(store, sid)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    in_cycle(store, sid)
    hub.refresh()
    assert hub.submit((sid, None), "use Postgres", now=True).ok
    store.move_compaction(sid, store.compaction(sid)["id"], "failed", "its host stopped")
    store.notice(sid, "Your host crashed and was relaunched")
    hub.refresh()
    assert [m["body"] for m in store.claim(sid)] == ["Your host crashed and was relaunched", "use Postgres"]


def test_the_old_cut_offs_go_on_open_and_at_an_end(db_file, store, sid):
    """#383: the #150 lock's settings rows (RETIRED_CUTOFF), which older code may still write."""
    from claude_wheelhouse.store import RETIRED_CUTOFF
    other = store.create_session("/tmp", name="other")
    for s in (sid, other):
        store.set_setting(RETIRED_CUTOFF + s, "3")
    Store(db_file)
    assert store.setting(RETIRED_CUTOFF + sid) is None and store.setting(RETIRED_CUTOFF + other) is None, "on open"
    store.set_setting(RETIRED_CUTOFF + sid, "3")
    store.end(sid)
    assert store.setting(RETIRED_CUTOFF + sid) is None, "at its end"


def test_an_answer_to_a_waiting_permission_goes_at_once_whatever_the_mode(hub, store, sid):
    ref = store.post_item(sid, "question", "which?")
    store.set_answer(sid, ref, '{"from": "AskUserQuestion"}')
    in_cycle(store, sid)
    assert hub.submit((sid, ref), "the first").ok
    assert not store.drafts(sid) and store.pending(sid), "sent, never queued: queueing is refused"


@pytest.mark.parametrize("state, status, ended, desc", [
    ("preparing", "dead", True, "its host died hard: failed by the sweep"),
    ("compacting", "dead", True, "dead mid-/compact: failed"),
    ("preparing", "live", False, "running: the host's to end"),
    ("compacting", "stalled", True, "its host wedged (no heartbeat): failed, so Relaunch is offered again"),
])
def test_the_sweep_ends_a_dead_sessions_cycle(hub, store, sid, monkeypatch, state, status, ended, desc):
    in_cycle(store, sid, state)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    hub.refresh()
    assert store.compaction(sid)["state"] == ("failed" if ended else state), desc


@pytest.mark.parametrize("abort, command, desc", [
    (False, None, "Keep waiting: closed, nothing interrupted"),
    (True, "interrupt", "Abort: the notes turn interrupted, which cancels the cycle"),
])
def test_notes_wait_buttons(hub, store, sid, abort, command, desc):
    from claude_wheelhouse.store import NOTES_WAIT
    in_cycle(store, sid)
    ref = store.post_marked_question(sid, "keep waiting?", "", NOTES_WAIT)
    assert hub.notes_wait(sid, ref, abort).ok, desc
    assert store.item(sid, ref)["status"] == "closed" and store.session(sid)["host_command"] == command, desc
    assert not hub.notes_wait(sid, ref, abort).ok, f"{desc}: once"


@pytest.mark.parametrize("act, desc", [
    (lambda h, sid: h.host_command(sid, "compact"), "Compact: refused, its host would never end the cycle"),
    (lambda h, sid: h.compact_then_relaunch(sid, (4242, 1)), "Relaunch, compact first: relaunched without compacting"),
])
def test_an_older_host_is_never_given_a_cycle(hub, store, sid, monkeypatch, act, desc):
    host(store, sid)
    store.db.execute("UPDATE sessions SET code_version = 23")
    monkeypatch.setattr(liveness, "is_alive", lambda pid, *a: True)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    monkeypatch.setattr(hub_mod.os, "kill", lambda *a: None)
    hub.refresh()
    done = act(hub, sid)
    assert store.compaction(sid)["state"] is None and not compacting_now(store.session(sid)), desc
    assert any("older wheelhouse code" in n.text for n in done.notices), f"{desc}: {done.notices}"


@pytest.mark.parametrize("runner_, shell, desc", [("tab", None, "a terminal tab"), ("sdk", "tab", "handed to a shell tab")])
def test_park_with_compact_first_is_refused_in_a_tab(hub, store, sid, monkeypatch, runner_, shell, desc):
    store.set_runner(sid, runner_)
    store.db.execute("UPDATE sessions SET shell = ?", (shell,))
    done = hub.ask(sid, "park", compact=True)
    assert not done.ok and "compaction isn't offered" in done.notices[0].text, desc
    assert store.session(sid)["park_requested_at"] is None and store.compaction(sid)["state"] is None, desc


@pytest.mark.parametrize("origin, age, state, desc", [
    ("person", 30, "requested", "pressed 30 s ago, not yet claimed: within CLAIM_WITHIN"),
    ("person", 61, "failed", "unclaimed past CLAIM_WITHIN (an older or wedged host): failed, unlocked"),
    ("park", 61, "requested", "Park's waits for its park, an hour, not CLAIM_WITHIN"),
    ("park", host_mod.PARK_WITHIN + 1, "failed", "Park's past its op's deadline: the op fails, its cycle with it"),
])
def test_an_unclaimed_cycle_has_a_deadline(hub, store, sid, monkeypatch, origin, age, state, desc):
    from datetime import datetime, timedelta, timezone
    host(store, sid)
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    store.queue(sid, "queued")
    if origin == "park":
        store.request(sid, "park", True)
    else:
        store.command(sid, "compact")
    at = (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(timespec="microseconds")
    store.db.execute("UPDATE sessions SET compaction_at = ?", (at,))
    if origin == "park":   # the op's deadline owns it (#249)
        store.db.execute("UPDATE sessions SET op_deadline = ?", (at,) if age > host_mod.PARK_WITHIN else (None,))
    hub.refresh()
    assert store.compaction(sid)["state"] == state, desc
    assert len(store.drafts(sid)) == 1, f"{desc}: drafts stay queued"


def test_a_refresh_with_no_stale_cycle_takes_no_write(hub, store, sid, monkeypatch):
    monkeypatch.setattr(liveness, "status", lambda s, **kw: "live")
    store.command(sid, "compact")
    monkeypatch.setattr(store, "expire_requested", lambda *a: pytest.fail("a write taken on a fresh cycle"))
    monkeypatch.setattr(store, "move_compaction", lambda *a: pytest.fail("a write taken on a live session"))
    hub.refresh()


@pytest.mark.parametrize("in_cycle, queued, desc", [
    (False, True, "no cycle: an answer to a waiting question queues in Queued mode, as before"),
    (True, False, "during a cycle: sent at once, as queueing is refused"),
])
def test_a_waiting_calls_answer_goes_at_once_only_during_a_cycle(hub, store, sid, in_cycle, queued, desc):
    ref = store.post_item(sid, "question", "which?")
    store.set_answer(sid, ref, '{"from": "AskUserQuestion"}')
    if in_cycle:
        store.command(sid, "compact")
    assert hub.submit((sid, ref), "the first").ok, desc
    assert bool(store.drafts(sid)) == queued and bool(store.pending(sid)) == (not queued), desc


T0 = 1761990000.0   # a cycle's first stage, epoch


def stages_at(*moves, cid="c0ffee01"):
    """A cycle's stages as the store gives them, each (state, seconds after T0, note)."""
    from datetime import datetime, timezone
    return [{"cycle_id": cid, "state": state, "at": datetime.fromtimestamp(T0 + t, timezone.utc).isoformat(timespec="microseconds"),
             "origin": "person", "note": note} for state, t, note in moves]


RUN = (("requested", 0, ""), ("preparing", 1, ""), ("compacting", 61, ""))


@pytest.mark.parametrize("moves, active, at, lines, dock, desc", [
    (RUN[:1], True, 0.5, [], "preparing", "requested: no line, overlaid as preparing"),
    (RUN[:2], True, 30, ["preparing (notes turn)"], "preparing", "preparing: its line, and the overlay"),
    (RUN, True, 90, ["preparing (notes turn)", "compacting"], "compacting", "compacting: a line a stage"),
    (RUN + (("completed", 102, "220k → 40k"),), False, 104, ["preparing (notes turn)", "compacting", "completed in 1 m 42 s · 220k → 40k"],
     "completed", "completed: its final frame overlaid within LINGER"),
    (RUN + (("completed", 102, ""),), False, 102 + 8, ["preparing (notes turn)", "compacting", "completed in 1 m 42 s"], None,
     "completed: the overlay gone LINGER seconds after"),
    (RUN[:2] + (("failed", 20, "its host stopped"),), False, 21, ["preparing (notes turn)", "failed: its host stopped"], "failed", "failed, with why"),
    (RUN[:2] + (("cancelled", 20, "aborted"),), False, 3600, ["preparing (notes turn)", "cancelled: aborted"], None, "cancelled long ago: no overlay"),
    (RUN[:2], False, 30, ["preparing (notes turn)"], None, "a cycle no longer active, not ended: never overlaid"),
])
def test_compaction_entries_are_plain_lines_and_one_dock(moves, active, at, lines, dock, desc):
    """#324: a plain line per stage in the conversation, no art and no crew; one dock entry for
    the overlay while the last cycle runs, or for LINGER seconds after its end."""
    from claude_wheelhouse import compactor
    from claude_wheelhouse.hub import compaction_entries
    out = compaction_entries(stages_at(*moves), active, T0 + at)
    assert {e.who for e in out} <= {"stage", "dock"}, f"{desc}: {out}"
    assert [e.text for e in out if e.who == "stage"] == ["Compaction: " + line for line in lines], desc
    docks = [compactor.docked(e.text) for e in out if e.who == "dock"]
    assert [(d.state, d.cycle) for d in docks] == ([(dock, "c0ffee01")] if dock else []), desc
    if docks:
        assert docks[0].since == T0 + moves[-1][1], f"{desc}: the stage's start"


def test_the_dock_carries_the_newest_excerpt_due():
    """#244, #324: the overlay's crew line is the cycle's newest excerpt due by now (seeded by
    the cycle, so every refresh agrees), none before its first window opens."""
    from claude_wheelhouse import compactor
    from claude_wheelhouse.hub import compaction_entries
    stages = stages_at(*RUN)
    scene = compactor.scene_for("c0ffee01", None)
    due = [e for t, e in compactor.schedule("c0ffee01", [(T0 + 1, T0 + 61), (T0 + 61, T0 + 90)], scene) if t <= T0 + 90]
    dock = compactor.docked(compaction_entries(stages, True, T0 + 90)[-1].text)
    assert dock.excerpt == due[-1] and len(due) >= 3, (dock, due)
    assert compactor.docked(compaction_entries(stages[:1], True, T0 + 0.5)[-1].text).excerpt == (), "requested: none yet"


@pytest.mark.parametrize("status, why", [("dead", "its host stopped"), ("stalled", "its host stalled")])
def test_the_sweep_says_why_on_the_task(hub, store, sid, monkeypatch, status, why):
    store.command(sid, "compact")
    store.take_command(sid)
    store.move_compaction(sid, store.compaction(sid)["id"], "preparing")
    monkeypatch.setattr(liveness, "status", lambda s, **kw: status)
    hub.refresh()
    ref = store.compaction(sid)["item"]
    assert store.item(sid, ref)["status"] == "blocked"
    assert store.thread(sid, ref)[-1]["body"] == f"failed: {why}"


def test_nothing_is_sent_on_a_compaction_task_and_fork_never_moves_it(hub, store, sid):
    store.command(sid, "compact")
    ref = store.compaction(sid)["item"]
    store.move_compaction(sid, store.compaction(sid)["id"], "failed", "its host stopped")   # blocked: MOVABLE's
    done = hub.submit((sid, ref), "why?", now=True)
    assert not done.ok and "the wheelhouse's own record of a compaction" in done.notices[0].text
    assert not store.pending(sid) and not store.drafts(sid)
    assert ref not in [r[0] for r in hub.fork_plan(sid).items], "Fork never offers it"


def test_a_wake_never_sends_on_a_compaction_task(hub, store, sid, opened):
    store.command(sid, "compact")
    ref = store.compaction(sid)["item"]
    store.move_compaction(sid, store.compaction(sid)["id"], "failed", "its host stopped")
    done = hub.wake_and_send(sid, ref, "why did it fail?")
    assert not done.ok and "own record of a compaction" in done.notices[0].text
    assert not opened and not store.pending(sid), "not woken, nothing sent"



@pytest.mark.parametrize("records, start_exists, want_dir, said, desc", [
    ([{"type": "user", "cwd": "WT"}], True, "WT", None, "the transcript's newest cwd: a worktree it cd'd into"),
    ([{"type": "user", "cwd": "START"}, {"type": "assistant", "cwd": "WT"}, {"type": "x"}], True, "WT", None,
     "the newest record that has one"),
    ([{"type": "user", "cwd": "WT"}, {"type": "assistant", "cwd": "GONE", "isSidechain": True}], True, "WT", None,
     "a subagent's record, elsewhere, never counts"),
    (None, True, "START", None, "no transcript: where it started"),
    ([{"type": "user", "cwd": "GONE"}], True, "HOME", "GONE is gone", "its directory gone: home, said"),
    (None, False, "HOME", "START is gone", "where it started gone too"),
    ("none", True, "HOME", None, "no session: home, nothing said"),
])
def test_open_shell_picks_the_sessions_live_directory(store, projects, monkeypatch, records, start_exists, want_dir,
                                                      said, desc):
    """#257: Shell opens where the session works now, else home with a notice naming the one gone."""
    root = projects / "dirs"
    paths = {"START": root / "start", "WT": root / "wt", "GONE": root / "gone", "HOME": root / "home"}
    for name in ("WT", "HOME") + (("START",) if start_exists else ()):
        paths[name].mkdir(parents=True)
    monkeypatch.setenv("HOME", str(paths["HOME"]))
    sid = store.create_session(str(paths["START"]), name="demo")
    if isinstance(records, list):
        folder = projects / "projects" / "p"
        folder.mkdir(parents=True)
        folder.joinpath(f"{sid}.jsonl").write_text(
            "".join(json.dumps({**r, **({"cwd": str(paths[r["cwd"]])} if "cwd" in r else {})}) + "\n" for r in records))
    opened = []
    monkeypatch.setattr(launch, "open_shell", lambda st, cwd, title, **kw: opened.append((cwd, title)))
    done = Hub(store).open_shell(None if records == "none" else sid)
    assert done.ok and opened == [(str(paths[want_dir]), "shell" if records == "none" else "demo")], desc
    warnings = [e.text.replace(str(root) + "/", "") for e in done.notices if e.severity == "warning"]
    assert (warnings[0].upper().startswith(said.split()[0]) if said else not warnings), f"{desc}: {warnings}"


@pytest.mark.parametrize("mode_, parked, busy, want, desc", [
    ("immediate", False, None, "sent", "Immediate: sent"),
    ("queued", False, None, "queued", "Queued: queued for Send"),
    ("queued", False, "runner = 'sdk', activity = 'thinking'", "queued", "Queued, mid-turn: queued for Send, as a typed answer is (#335)"),
    ("immediate", False, "runner = 'sdk', activity = 'thinking'", "sent", "Immediate, mid-turn: sent, as a typed answer is (#335)"),
    ("queued", True, None, "queued", "Queued, parked: queued, for the resume"),
    ("immediate", True, None, "sent", "Immediate, parked: sent, as a typed answer is, delivered on resume (#335)"),
    ("immediate", False, "compaction = 'compacting', compaction_origin = 'person'", "queued",
     "compacting (blue): queued, never refused (D232)"),
    ("immediate", False, "op = 'park', op_state = 'told'", "queued", "parking (blue): queued, never refused"),
    ("immediate", False, "op = 'relaunch', op_state = 'starting'", "queued", "relaunching (blue): queued"),
    ("immediate", False, "compaction = 'requested', compaction_origin = 'quiet'", "sent",
     "the quiet mark's cycle: called off and sent, as a person's answer"),
])
def test_send_or_queue(store, sid, mode_, parked, busy, want, desc):
    """#257, #335: a run's output goes as a typed answer on its item would (Hub.submit), through
    #249's one busy check (operating)."""
    ref = store.post_command(sid, "ls", "List")[0]
    store.db.execute("UPDATE sessions SET send_mode = ?, parked = ?", (mode_, int(parked)))
    if busy:
        store.db.execute(f"UPDATE sessions SET {busy}")
        assert "activity" not in busy or hub_mod.working({**dict(store.session(sid)), "running": 0}), f"{desc}: mid-turn"
    assert hub_mod.send_or_queue(store, sid, ref, "out") == want, desc
    queued = [m["body"] for m in store.drafts(sid)]
    assert queued == (["out"] if want == "queued" else []), desc
    if not busy or busy == "runner = 'sdk', activity = 'thinking'":   # a typed answer on the same item goes the same way
        hub = Hub(store)
        hub.dead = hub.sends_at_once = lambda *_: False
        hub.submit((sid, ref), "typed")
        assert ("typed" in [m["body"] for m in store.drafts(sid)]) == (want == "queued"), f"{desc}: typed"


@pytest.mark.parametrize("parked, busy, want, desc", [
    (False, None, "sent", "Queued: sent at once, the queue bypassed"),
    (False, "runner = 'sdk', activity = 'thinking'", "sent", "Queued, mid-turn: sent at once, as Alt+S sends"),
    (True, None, "sent", "Queued, parked: sent, delivered on resume, as Alt+S sends"),
    (False, "op = 'park', op_state = 'told'", "queued", "parking (blue): still queued, never refused (D232)"),
])
def test_send_or_queue_now(store, sid, parked, busy, want, desc):
    """#365: Run, send now's output goes at once whatever the mode, as a typed answer's Alt+S
    (Hub.submit's now), the session's mode and the rest of its queue left as they are."""
    ref = store.post_command(sid, "ls", "List")[0]
    store.queue(sid, "earlier", None)
    store.db.execute("UPDATE sessions SET send_mode = 'queued', parked = ?", (int(parked),))
    if busy:
        store.db.execute(f"UPDATE sessions SET {busy}")
    assert hub_mod.send_or_queue(store, sid, ref, "out", now=True) == want, desc
    assert [m["body"] for m in store.drafts(sid)] == (["earlier", "out"] if want == "queued" else ["earlier"]), desc
    assert store.session(sid)["send_mode"] == "queued", f"{desc}: the mode as it was"


def test_send_or_queue_busy_after_the_look(store, sid, monkeypatch):
    """The send refused as busy (an operation under way): queued, not lost (#249, #257)."""
    ref = store.post_command(sid, "ls", "List")[0]
    store.db.execute("UPDATE sessions SET send_mode = 'immediate'")

    def busy(*_, **__):
        raise Busy("demo", "send", "park")
    monkeypatch.setattr(store, "send", busy)
    assert hub_mod.send_or_queue(store, sid, ref, "out") == "queued"
    assert [m["body"] for m in store.drafts(sid)] == ["out"]


@pytest.mark.parametrize("text, send, now, gone, ok, note, desc", [
    ("ls", False, False, False, True, "started", "as suggested, unticked: started, noted"),
    ("ls -l", False, False, False, True, "started, edited", "edited: noted so"),
    ("ls", True, False, False, True, None, "ticked: run, the output its record"),
    ("ls", True, True, False, True, None, "Run, send now: the output to go at once (#365)"),
    ("ls", False, True, False, True, "started", "now without the output: nothing to send at once"),
    ("ls", False, False, True, False, None, "its directory gone: refused, nothing run"),
])
def test_run_command(store, projects, monkeypatch, text, send, now, gone, ok, note, desc):
    """#257: Run writes a 0600 file and opens a tab whose command line carries only the
    database's path and the key; refused rather than run elsewhere when the directory's gone."""
    work = projects / "work"
    work.mkdir()
    sid = store.create_session(str(work), name="demo")
    ref = store.post_command(sid, "ls", "List")[0]
    if gone:
        work.rmdir()
    opened = []
    monkeypatch.setattr(launch, "open_shell", lambda st, cwd, title, command=None, note="": opened.append((cwd, command)))
    done = Hub(store).run_command(sid, ref, text, send, now)
    assert done.ok == ok, desc
    item = store.item(sid, ref)
    assert item["status"] == ("running" if ok else "open"), \
        f"{desc}: running till the tab says how the run ended (#335, #339); refused, still open"
    notes = [m["body"] for m in store.thread(sid, ref) if m["kind"] == "run"]
    assert [n.split(" ", 2)[0] + (", edited" if n.endswith("edited") else "") for n in notes] == \
        ([note] if note else []), desc
    if not ok:
        assert opened == [] and "gone" in done.notices[0].text, desc
        return
    (cwd, command), = opened
    assert cwd == str(work) and command[2:5] == ["claude_wheelhouse", "shell", "--db"], desc
    assert command[5] == str(store.path), f"{desc}: the database, a scratch one too"
    payload = json.loads((store.path.parent / "shell" / command[6]).read_text())
    assert (payload["text"], payload["want"], payload["edited"], payload["now"]) == \
        (text, send, text != "ls", send and now), desc
    assert done.notices[-1].text.endswith(" at once if it can") == (send and now), f"{desc}: {done.notices[-1].text}"


def test_close_and_reopen_a_command(store, sid):
    ref = store.post_command(sid, "ls", "List")[0]
    hub = Hub(store)
    hub.close(sid, ref, True)
    assert store.item(sid, ref)["status"] == "closed"
    hub.close(sid, ref, False)
    assert store.item(sid, ref)["status"] == "open"


def test_a_runs_note_is_never_the_sessions(store, sid):
    """#257: the note an unsent run leaves is the person's alone: the session's view of the
    thread leaves it out, and it never makes the item await a reply."""
    ref = store.post_command(sid, "ls", "List")[0]
    store.ran(sid, ref, "ran 14:05")
    assert [m["body"] for m in store.thread(sid, ref)] == ["ran 14:05"]
    assert list(store.thread(sid, ref, in_flight=False)) == []
    assert (sid, ref) not in store.awaiting()


@pytest.mark.parametrize("code, output, status, note, desc", [
    (0, "done", "run", "succeeded", "exit 0: run, Run gone"),
    (2, "a\nb\nfatal: not a repo", "failed", "failed, exit 2\n\na\nb\nfatal: not a repo",
     "captured, failed: the exit code and the output's tail, Run kept"),
    (1, None, "failed", "failed, exit 1", "unticked, failed: the exit code alone"),
    (0, "\n".join(map(str, range(50))), "run", "succeeded", "succeeded: no output kept"),
    (3, "\n".join(map(str, range(50))), "failed", "failed, exit 3\n\n" + "\n".join(map(str, range(30, 50))),
     "a long capture: its last TAIL_LINES lines"),
])
def test_a_runs_outcome(store, sid, code, output, status, note, desc):
    """#335: the quick shell's tab records how a run ended, straight into the store, so it
    lands even when the command stops the daemon."""
    ref = store.post_command(sid, "make stop", "Stop it")[0]
    quickshell.ended(store.path, sid, ref, code, output)
    assert store.item(sid, ref)["status"] == status, desc
    body, = [m["body"] for m in store.thread(sid, ref) if m["kind"] == "run"]
    assert body.split(": ", 1)[1] == note, desc
    assert list(store.thread(sid, ref, in_flight=False)) == [], f"{desc}: never the session's"


def test_a_closed_command_stays_closed_whatever_its_run(store, sid):
    ref = store.post_command(sid, "ls", "List")[0]
    store.close_command(sid, ref)
    quickshell.ended(store.path, sid, ref, 1)
    assert store.item(sid, ref)["status"] == "closed"


def test_old_new_commands_become_open(store, sid):
    """#335: a command posted under older code, status new, waits as an open question does."""
    ref = store.post_command(sid, "ls", "List")[0]
    store.db.execute("UPDATE items SET status = 'new' WHERE ref = ?", (ref,))
    assert Store(store.path).item(sid, ref)["status"] == "open"


@pytest.mark.parametrize("spec, failed, desc", [
    ("status*", False, "the default order: a command not yet run among the open questions, at the top"),
    ("status*", True, "the default order: a failed run with the blocked, above what's running"),
    ("status▲", False, "Status ▲: a command not yet run where an open question sorts"),
    ("status▲", True, "Status ▲: a failed run with the blocked"),
])
def test_a_command_waiting_on_the_person_sorts_as_an_open_question(store, sid, spec, failed, desc):
    """#335: a command not yet run is the person's move, as an open question is."""
    from claude_wheelhouse import ordering
    task = store.post_item(sid, "task", "work", status="running")
    question = store.post_item(sid, "question", "which db?")
    ref = store.post_command(sid, "ls", "List")[0]
    if failed:
        store.outcome(sid, ref, 1)
    blocked = store.post_item(sid, "task", "stuck", status="blocked") if failed else None
    keys = {it["ref"]: ordering.item_key(spec, it)[0] for it in store.items(sid)}
    assert keys[ref] < keys[task], f"{desc}: above what's running"
    same = blocked if failed else question
    assert keys[ref][:2] == keys[same][:2] if spec == "status▲" else \
        store_mod.inbox_rank(store.item(sid, ref))[0] == store_mod.inbox_rank(store.item(sid, same))[0], desc


@pytest.mark.parametrize("before, opens, ok, after, desc", [
    ("open", "write", False, "open", "the run's file couldn't be written: back to open, nothing opened"),
    ("open", True, True, "running", "accepted: running before the tab opens, Run disabled everywhere"),
    ("failed", True, True, "running", "a failed run tried again: running"),
    ("running", True, False, "running", "running already (another app's Run): refused, no second tab"),
    ("run", True, False, "run", "run well already: refused"),
    ("open", False, False, "open", "the tab never opened: back to open, Run enabled"),
    ("failed", False, False, "failed", "the tab never opened on a retry: back to failed, Run enabled"),
])
def test_run_command_sets_running(store, projects, monkeypatch, before, opens, ok, after, desc):
    """#339: the daemon marks a command running when it accepts the run, before the tab can
    report, so every attached app disables Run; a run it can't start leaves the status as was."""
    work = projects / "work"
    work.mkdir()
    sid = store.create_session(str(work), name="demo")
    ref = store.post_command(sid, "ls", "List")[0]
    store.db.execute("UPDATE items SET status = ? WHERE ref = ?", (before, ref))
    seen = []

    def open_shell(st, cwd, title, command=None, note=""):
        seen.append(store.item(sid, ref)["status"])
        if not opens:
            raise OSError("wt.exe not found")
    monkeypatch.setattr(launch, "open_shell", open_shell)
    if opens == "write":
        monkeypatch.setattr(quickshell, "write", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    done = Hub(store).run_command(sid, ref, "ls", False)
    assert done.ok == ok, desc
    assert store.item(sid, ref)["status"] == after, desc
    assert seen == (["running"] if before in store_mod.RUNNABLE and opens != "write" else []), \
        f"{desc}: running as the tab opens"


TAB = [4242, 99, "boot"]


@pytest.mark.parametrize("tab, age, alive, waking, outcome, status, note, desc", [
    (TAB, 5, False, False, None, "failed", "failed, its tab closed before the run ended",
     "its tab gone with no outcome (closed, killed, rebooted): failed, saying so, Run enabled"),
    (TAB, 5, True, False, None, "running", None, "its tab alive: still running, however long"),
    (TAB, 5, False, False, 0, "run", "succeeded", "the outcome written before the tab went: run, as it said"),
    (None, 120, False, False, None, "failed", "no tab took the run up within 90 s",
     "no tab took it up in RUN_GRACE: failed, saying so"),
    (None, 30, False, False, None, "running", None, "no tab yet, within RUN_GRACE: still running"),
    (None, 120, False, True, None, "running", None, "no tab yet, just woken: a late tab given its chance"),
])
def test_a_run_that_never_reports_fails(store, sid, monkeypatch, tab, age, alive, waking, outcome, status, note, desc):
    """#339: Run is never disabled for ever: a running command whose tab's process has gone
    without an outcome, or that no tab took up, fails with why on the item."""
    ref = store.post_command(sid, "make stop", "Stop it")[0]
    store.start_run(sid, ref)
    when = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat(timespec="seconds")
    store.db.execute("UPDATE items SET run_at = ? WHERE ref = ?", (when, ref))
    if tab:
        store.run_taken(sid, ref, *tab)
    if outcome is not None:
        store.outcome(sid, ref, outcome)
    checked = []
    monkeypatch.setattr(liveness, "is_alive", lambda *a: checked.append(list(a)) or alive)
    hub = Hub(store)
    hub.waking = waking
    hub.sweep_runs()
    assert store.item(sid, ref)["status"] == status, desc
    notes = [m["body"].split(": ", 1)[1] for m in store.thread(sid, ref) if m["kind"] == "run"]
    assert notes == ([note] if note else []), desc
    assert checked == ([TAB] if tab and outcome is None else []), f"{desc}: the tab recorded is the one checked"
    assert list(store.thread(sid, ref, in_flight=False)) == [], f"{desc}: never the session's"


def test_the_tab_records_its_own_process(store, sid, monkeypatch):
    """#339: the tab's process, which becomes its bash, is kept on the running item."""
    ref = store.post_command(sid, "ls", "List")[0]
    store.start_run(sid, ref)
    quickshell.taken(store.path, sid, ref)
    pid, start, boot = json.loads(store.item(sid, ref)["run_tab"])
    assert (pid, start, boot) == (os.getpid(), liveness.start_time(os.getpid()), liveness.boot_id())
    assert liveness.is_alive(pid, start, boot), "this very process, alive"


@pytest.mark.parametrize("spec, desc", [
    ("status*", "the default order: a running command with running work, below the open questions"),
    ("status▲", "Status ▲: a running command where running work sorts"),
])
def test_a_running_command_sorts_as_running_work(store, sid, spec, desc):
    """#339: a running command needs nothing of the person: not ranked as an open question."""
    from claude_wheelhouse import ordering
    task = store.post_item(sid, "task", "work", status="running")
    question = store.post_item(sid, "question", "which db?")
    ref = store.post_command(sid, "ls", "List")[0]
    store.start_run(sid, ref)
    keys = {it["ref"]: ordering.item_key(spec, it)[0] for it in store.items(sid)}
    assert keys[question] < keys[ref], f"{desc}: below the open question"
    assert keys[ref][:2] == keys[task][:2] if spec == "status▲" else \
        store_mod.inbox_rank(store.item(sid, ref))[0] == store_mod.inbox_rank(store.item(sid, task))[0], desc


def test_a_running_command_suggested_again_keeps_running(store, sid):
    """#339: the session suggesting it again doesn't re-enable Run mid-run."""
    ref = store.post_command(sid, "ls", "List")[0]
    store.start_run(sid, ref)
    store.post_command(sid, "ls", "List again")
    assert store.item(sid, ref)["status"] == "running"


def test_a_running_command_never_makes_its_session_busy(store, sid):
    """#339: a running command is the person's shell, not the session's turn: no busy session,
    no "mid-turn" warning on Relaunch."""
    ref = store.post_command(sid, "make dev", "Serve it")[0]
    store.start_run(sid, ref)
    row = lambda: next(r for r in store.sessions() if r["id"] == sid)
    assert row()["running"] == 0 and not hub_mod.working(row()), "a running command: not busy"
    store.post_item(sid, "task", "work", status="running")
    assert hub_mod.working(row()), "a running task still makes it busy"


@pytest.mark.parametrize("post, answered, label, desc", [
    ("permission", False, "**you · queued behind P1**", "a permission open: queued behind it, not sending"),
    ("question", False, "**you · queued behind Q1**", "Claude's own question open: queued behind it"),
    ("permission", True, "**you · sending**", "the permission answered: sending again"),
    (None, False, "**you · sending**", "nothing waited on: sending"),
])
def test_a_message_sent_while_the_turn_waits_on_the_person_is_queued_behind_it(hub, store, tmp_path, post, answered,
                                                                                 label, desc):
    """#423: a session blocked on a permission or its own question takes nothing up until
    that's answered, so a message sent meanwhile says what it's queued behind."""
    sid = store.create_session(str(tmp_path), name="hosted", runner="sdk")
    if post == "permission":
        ref = store.post_item(sid, "permission", "Bash: gh pr merge 531")
        if answered:
            store.answer_permission(sid, ref, "allow")
    elif post == "question":
        ref = store.post_item(sid, "question", "Format")
        store.set_answer(sid, ref, store_mod.HOST_QUESTION)
    store.post_item(sid, "question", "a question of the session's own, never waited on")
    store.send(sid, "ship it")
    mine = [md.split("\n\n", 1)[0] for who, md in hub.conversation(sid) if who == "you"]
    assert mine == [label], desc
