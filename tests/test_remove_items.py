"""remove_items (#440): a session removes its own items from the person's inbox, as their Delete
key does, with one record line for the person, and a removed item never comes back by itself."""

import pytest

from claude_wheelhouse import mcp_server
from claude_wheelhouse.hub import close_item
from claude_wheelhouse.store import REMOVAL_TRACE, Store, standing

PR = "https://github.com/acme/av/pull/12"


@pytest.fixture
def me(store, sid):
    mcp_server._store, mcp_server._sid = store, sid
    return sid


def doc(store, sid, tmp_path, name="plan.md", **kw) -> str:
    path = tmp_path / name
    path.write_text("# plan\n")
    return store.post_doc(sid, name, str(path), **kw)


def under(store, sid, child, parent):
    store.db.execute("UPDATE items SET parent_ref = ? WHERE session_id = ? AND ref = ?", (parent, sid, child))


def remove(refs, why="obsolete") -> str:
    return mcp_server.remove_items(refs, why)


def trace(store, sid, tmp_path):
    close = [store.post_item(sid, "task", "old", status="done")]
    remove(close)
    return next(r["ref"] for r in store.items(sid) if r["answer"] == REMOVAL_TRACE)


# (set up the session's items, return the ref to remove; what it is kept for, None if removed; desc)
CASES = [
    (lambda s, sid, p: s.post_item(sid, "task", "shipped", status="done"), None, "a done task"),
    (lambda s, sid, p: s.post_item(sid, "task", "gave up", status="dropped"), None, "a dropped task"),
    (lambda s, sid, p: s.post_item(sid, "agent", "review", status="failed"), None, "a failed subagent"),
    (lambda s, sid, p: s.post_item(sid, "decision", "chose sqlite", why="local"), None, "an unseen decision"),
    (lambda s, sid, p: doc(s, sid, p), None, "a doc, pinned by default"),
    (lambda s, sid, p: s.post_pr(sid, PR, "the fix"), None, "a PR row"),
    (lambda s, sid, p: s.post_command(sid, "gh auth login", "sign in")[0], None, "a suggested command"),
    (lambda s, sid, p: s.post_item(sid, "task", "kept", status="done", pinned=True), None,
     "a task the session pinned itself"),
    (lambda s, sid, p: s.post_item(sid, "task", "under way", status="running"),
     "a running task: only a settled one can go", "a running task"),
    (lambda s, sid, p: s.post_item(sid, "task", "stuck", status="blocked"),
     "a blocked task: only a settled one can go", "a blocked task"),
    (lambda s, sid, p: s.post_item(sid, "agent", "review", status="running"),
     "a running agent: only a settled one can go", "a running subagent"),
    (lambda s, sid, p: s.post_item(sid, "question", "which db?"), "an open question, waiting on the person",
     "an open question"),
    (lambda s, sid, p: s.post_item(sid, "question", "which db?", status="answered"), "a question: the person's to close",
     "an answered question"),
    (lambda s, sid, p: (ref := doc(s, sid, p), s.set_pinned(sid, ref, True))[0], "pinned by the person",
     "a doc the person pinned"),
    (lambda s, sid, p: (ref := s.post_item(sid, "decision", "chose sqlite", why="local"),
                        s.send(sid, "why not postgres?", ref))[0],
     "the person's message on it awaits your reply", "a decision the person asked about"),
    (lambda s, sid, p: (ref := s.post_item(sid, "task", "shipped", status="done"), s.queue(sid, "and docs?", ref))[0],
     "the person's message on it awaits your reply", "a task with the person's answer queued"),
    (lambda s, sid, p: (ref := s.post_item(sid, "task", "parent", status="done"),
                        under(s, sid, s.post_item(sid, "question", "under it"), ref))[0],
     "an open question under it, waiting on the person", "an open question under it"),
    (lambda s, sid, p: (ref := s.post_item(sid, "task", "parent", status="done"),
                        under(s, sid, q := s.post_item(sid, "task", "child", status="done"), ref),
                        s.send(sid, "redo this", q))[0],
     "the person's message on T2 under it awaits your reply", "the person's word on a child"),
    (lambda s, sid, p: trace(s, sid, p), "a record of a removal: the person's to delete", "a removal's record"),
    (lambda s, sid, p: "T9", "no such item in this session", "a ref it hasn't"),
]


@pytest.mark.parametrize("setup, kept, desc", CASES, ids=[c[2] for c in CASES])
def test_what_remove_items_takes(store, me, tmp_path, setup, kept, desc):
    ref = setup(store, me, tmp_path)
    said = remove([ref])
    item = store.item(me, ref)
    if kept is None:
        assert said.startswith(f"removed 1: {ref} "), f"{desc}: {said}"
        assert standing(item) == "finished", f"{desc}: off the inbox"
    else:
        assert f"kept {ref} ({kept})" in said, f"{desc}: {said}"
        assert item is None or standing(item) != "finished" or item["answer"] == REMOVAL_TRACE, f"{desc}: left alone"


def test_the_rest_go_when_some_are_refused(store, me):
    store.post_item(me, "task", "shipped", status="done")
    store.post_item(me, "question", "which db?")
    store.post_item(me, "decision", "chose sqlite", why="local")
    assert remove(["T1", "Q1", "#D1", "T1"]) == (
        "removed 2: T1, D1 (the person's record of it: T2); kept Q1 (an open question, waiting on the person)")


def test_another_sessions_items_are_out_of_reach(store, me, tmp_path):
    other = store.create_session(str(tmp_path), name="other")
    store.post_item(other, "task", "theirs", status="done")
    assert remove(["T1"]) == "removed nothing; kept T1 (no such item in this session)"
    assert store.item(other, "T1")["dismissed"] is None


def test_the_record_for_the_person(store, me, tmp_path):
    for n in range(11):
        store.post_item(me, "decision", f"choice {n}", why="local")
    store.close_decision(me, "D2")   # seen and closed already: finished
    store.mark_seen(me, "D3")
    refs = [f"D{n}" for n in range(1, 12)]
    said = remove(refs, "superseded by the new plan")
    assert said.startswith("removed 10: D1, D3, ") and "kept D2 (removed already)" in said, said
    record = store.item(me, "T1")
    assert record["status"] == "done" and record["answer"] == REMOVAL_TRACE
    assert record["title"] == ("removed 10 items: D1, D3, D4, D5, D6, D7, D8, D9, D10, D11 (superseded by the new plan); "
                               "unseen decisions among them: D1, D4, D5, D6, D7, D8, D9, D10, D11")
    assert "- D3 (decision): choice 2" in record["body"] and "Ctrl+R" in record["body"]
    assert [m["body"] for m in store.thread(me, "D1")] == ["removed by its session (T1): superseded by the new plan"]
    assert not any(r["answer"] == REMOVAL_TRACE for r in store.items(me) if r["ref"] != "T1"), "one record a call"


def test_a_removed_item_can_be_brought_back(store, me, tmp_path):
    ref = doc(store, me, tmp_path)
    remove([ref, store.post_item(me, "decision", "chose sqlite", why="local")])
    for r in (ref, "D1"):   # Ctrl+R, on the person's list with finished items shown
        close_item(store, me, r, False)
        assert standing(store.item(me, r)) != "finished", r


def test_nothing_automatic_brings_one_back(store, me, tmp_path):
    pr = store.post_pr(me, PR, "the fix")
    remove([pr])
    assert store.post_pr(me, PR, "the fix", detected=True) is None, "the hook finding it again makes nothing"
    store.post_pr(me, PR, "the fix, retitled")
    store.set_pr_states({PR: "merged"})
    assert standing(store.item(me, pr)) == "finished", "neither a re-post nor GitHub's merge brings it back"


def test_a_doc_posted_again_comes_back(store, me, tmp_path):
    ref = doc(store, me, tmp_path)
    remove([ref])
    assert doc(store, me, tmp_path) == ref
    assert standing(store.item(me, ref)) != "finished", "the session says it matters again"


def test_a_pin_from_before_counts_as_the_persons_except_a_docs(db_file, tmp_path):
    store = Store(db_file)
    sid = store.create_session(str(tmp_path), name="demo")
    store.post_item(sid, "task", "kept", status="done", pinned=True)
    doc(store, sid, tmp_path)
    store.db.execute("ALTER TABLE items DROP COLUMN person_pinned")
    store.db.close()
    store = Store(db_file)
    assert {r["ref"]: r["person_pinned"] for r in store.items(sid)} == {"T1": 1, "M1": 0}
