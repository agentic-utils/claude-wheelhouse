"""The wheelhouse MCP server, one per launched session (stdio).

It keeps a heartbeat going, which is only a 'stalled' hint; see liveness.py. The
session's Claude process was registered by `claude_wheelhouse run` before it exec'd Claude.
"""

import functools
import getpass
import os
import threading
import time
from datetime import datetime

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import authcheck, docroots, features, fingerprint, hub, liveness, models, monitor, steps, transcript, watchdog
from .store import (COORDINATOR, COORDINATOR_NAME, FROM_COORDINATOR, GONE_TEXT, OFFERS_RULE, PERMISSION_DECISIONS,
                    REMOVAL_TRACE, Refused, SessionGone, Store, can_queue, closable, family, is_coordinator, mcp_named,
                    mcp_servers, operating, person_pinned, pinned, redacted, runner, standing, wheelhouse_item)
from .store import mode as send_mode

HEARTBEAT_SECONDS = 30
STOP_AFTER = 1   # seconds after park_session or end_session replies before its Claude Code is stopped

server = MCPServer("wheelhouse", instructions="Wheelhouse: post and update tasks and questions; read "
                   "the person's answers. It tracks your subagents itself. See the wheelhouse protocol.")
TOOLS = []   # registered tool functions, in order: `claude-wheelhouse protocol` lists them
COORDINATOR_TOOLS = []   # the coordinator's own (#413): listed to no other session (main)
_store: Store | None = None
_sid = ""


def wheelhouse_tool(fn):
    """Register a tool that answers plainly once the session's wheelhouse data has gone,
    instead of failing with a raw database error. A refused call (bad kind, status or ref)
    goes back as a ToolError so the session reads the reason, not a bare failure."""
    @functools.wraps(fn)
    def tool(*args, **kwargs):
        if _store.session(_sid) is None:
            return GONE_TEXT
        try:
            return fn(*args, **kwargs)
        except SessionGone:
            return GONE_TEXT
        except (ValueError, KeyError) as e:
            raise ToolError(e.args[0] if e.args else str(e)) from e
    TOOLS.append(fn)
    return server.tool()(tool)


@wheelhouse_tool
def post_item(kind: str, title: str, body: str = "", status: str | None = None, why: str = "",
              alternative: str = "", reverse: str = "", path: str = "", parent: str = "",
              pinned: bool | None = None, url: str = "") -> str:
    """Create a task, question, agent, decision, doc or pr item in the wheelhouse. kind: task |
    question | agent | decision | doc | pr. Returns the item's ref (T1, Q1, A1, D1, M1, repo#PR108...). Write
    the full detail in body, once. A decision (see the protocol) also needs why, one short
    line: the option passed over, the reason, how to undo it. It takes no status. The
    wheelhouse posts agent items for your subagents itself: don't post those. (alternative and
    reverse are an older protocol's: they join why.) Posting a task or question may also list
    what is still open: correct any of it that's finished.
    A doc is a markdown document you wrote for the person to read: a design, plan, report or
    review, wherever it lives, ~/.claude included. Not your scratch, working notes, briefs,
    hand-backs or memory files. Give its absolute path (the file must exist) and a short
    title, and parent, the ref of the task, question or decision it belongs to, if any.
    Post the same path again when you've changed the doc: the person sees it marked updated.
    pinned: kept out of reach of the person clearing their inbox. A doc is pinned unless you
    say pinned=false, for a scratch report not worth keeping once read; anything else is
    unpinned unless you say pinned=true. The person can pin or unpin any item, and a doc
    posted again keeps the pin they set.
    A pr is a pull request you made: the wheelhouse finds those made with `gh pr create` (or
    the GitHub MCP server's create_pull_request) itself. Post one you made some other way (the
    web, another tool) with its url, https://github.com/<owner>/<repo>/pull/<n>, and a title;
    its ref is its repo's name and the number, repo#PR108. Post the same url again with parent, the ref of the task it was
    made for, to file it there. It takes no status: GitHub's is shown. A GitLab merge request
    on any GitLab host is a pr too: made with `glab mr create` it is found itself, else post
    its url, https://<host>/<group>/<project>/-/merge_requests/<n>, the same way; its status
    is GitLab's."""
    if kind == "permission":   # the host posts these from Claude Code's own permission check
        raise ValueError("kind must be task, question, agent, decision, doc or pr")
    if kind == "pr":
        if body or status or why or alternative or reverse or path:
            raise ValueError("a pr takes title, url, parent and pinned only: its status comes from GitHub")
        return _store.post_pr(_sid, url, title, parent or None, bool(pinned))
    if url:
        raise ValueError("url: only a pr takes this")
    if kind == "doc":
        if body or status or why or alternative or reverse:
            raise ValueError("a doc takes title, path and parent only: the file is its content")
        return _store.post_doc(_sid, title, path, parent or None, pinned is not False)
    if path or parent:
        raise ValueError("path and parent: only a doc takes these")
    if kind != "decision":   # refused by name: only a decision takes these
        ref = _store.post_item(_sid, kind, title, body, status, bool(pinned), why=why, alternative=alternative,
                               reverse=reverse)
        return ref + still_open() if kind in ("task", "question") else ref
    return _store.post_item(_sid, kind, title, body, status, bool(pinned), why=one_why(why, alternative, reverse))


@wheelhouse_tool
def suggest_command(command: str, why: str, want_output: bool = False) -> str:
    """Ask the person to run a shell command themselves: one that needs their credentials,
    their eyes, or their machine outside your sandbox. Use this, not a code block for them to
    copy. It shows in their inbox as a command item (C1, C2...) with a Run button, which opens
    it in an editable box: they may change it before running, in a new terminal tab in your
    working directory. why: one line saying what it does or shows. command: plain printable
    ASCII and newlines only, at most 20 lines and 2000 characters; write a placeholder as
    <name>. Refused otherwise, saying where. want_output=True if you need what it prints: the
    output then comes back as their reply on the item when they run it, unless they untick
    that. Without it you see nothing, so don't wait for it. Its status is the person's: open
    until they run it, running while it runs, run once a run exits 0, failed when one doesn't
    (or its tab closes before it ends). Suggesting the same command again updates its item
    and opens it again, unless it is running. Returns "C4: shown", with a line for each CLI
    it uses that may need signing in (gcloud, gh, aws...): suggest that CLI's login too."""
    ref, _ = _store.post_command(_sid, command, why, bool(want_output))
    return "\n".join([f"{ref}: shown", *authcheck.notes(command, ref)])   # posted first: a check takes up to 10 s


def remove_skip(busy: set):
    """remove_items' rule (#440): why it leaves an item alone, None if it removes it. What
    Delete refuses, and more: only a doc, decision, PR, command, or task or subagent once
    settled; never one the person pinned themselves (a doc's default pin, or the session's
    own, doesn't count), one with the person's word on it awaiting a reply (busy), nor one with
    an open question, or such a word, under it. An unseen decision goes: the record names it."""
    def skip(item, kin: list) -> str | None:
        if item is None or wheelhouse_item(item["answer"]):
            return "no such item in this session"
        if item["answer"] == REMOVAL_TRACE:
            return "a record of a removal: the person's to delete"
        if item["kind"] not in REMOVABLE:
            return (f"a {item['kind']}: the person's to close" if item["kind"] != "question" or item["status"] != "open"
                    else "an open question, waiting on the person")
        if not closable(item):
            return f"a {item['status']} {item['kind']}: only a settled one can go"
        if person_pinned(item):
            return "pinned by the person"
        if (sid := item["session_id"], item["ref"]) in busy:
            return "the person's message on it awaits your reply"
        if any(map(open_question, kin)):
            return "an open question under it, waiting on the person"
        if waiting := [k["ref"] for k in kin if (sid, k["ref"]) in busy]:
            return f"the person's message on {', '.join(waiting)} under it awaits your reply"
        return "removed already" if standing(item) == "finished" else None
    return skip


# what remove_items may take: never a question or permission, the person's to close
REMOVABLE = ("doc", "decision", "pr", "command", "task", "agent")


@wheelhouse_tool
def remove_items(refs: list[str], why: str) -> str:
    """Remove items of your own from the person's inbox, as their Delete key does: a doc, a
    decision (unseen ones too), a PR row (never the PR itself), a suggested command, a task or
    subagent once it is done, dropped or failed, with whatever is under it. Use it when items
    are obsolete, or the person asks you to prune. why: one short line, shown to the person.
    Each ref is refused, with its reason, while the rest go: a question, one with an open
    question under it, a running or blocked task or subagent, one with the person's message
    on it you haven't answered, and one the person pinned. The person sees one line, "removed
    3 items: D1, D3, M2 (why)", and can bring any back. A removed item stays removed: posting
    a doc's path again brings it back, as you're saying it matters again, but nothing
    automatic does (a PR found again, GitHub's status). Returns what went and what didn't."""
    why = " ".join(why.split())
    if not why:
        raise ValueError("why must say, in one short line, why these items can go")
    if not refs:
        raise ValueError("refs must name at least one of your items")
    busy = _store.awaiting() | {(m["session_id"], m["item_ref"]) for m in _store.drafts(_sid)}
    done, skipped = clear(_sid, refs, remove_skip(busy), unpin=True)
    said = []
    if done:
        record = _store.record_removal(_sid, done, why)
        said.append(f"removed {len(done)}: {', '.join(r['ref'] for r in done)} (the person's record of it: {record})")
    else:
        said.append("removed nothing")
    if skipped:
        said.append(f"kept {', '.join(skipped)}")
    return "; ".join(said)


# a change of work: a task finished or dropped, a question answered. Its reply lists what is
# still open (still_open), as posting a task or question does
FINISHING = {"done", "dropped", "answered"}


def still_open() -> str:
    """The items the wheelhouse doubts are still open (Store.in_doubt), to append to a reply
    that marks a change of work; nothing when none is in doubt."""
    doubted = _store.in_doubt(_sid)
    return f". Still open: {', '.join(doubted)}" if doubted else ""


def one_why(why: str, alternative: str = "", reverse: str = "") -> str:
    """A decision's why, with an older protocol's alternative and reverse folded in, so a
    session still writing three fields loses neither."""
    why, alternative, reverse = why.strip(), alternative.strip(), reverse.strip()
    head = ": ".join(p for p in (f"over {alternative}" if alternative else "", why) if p)
    return "; ".join(p for p in (head, f"undo: {reverse}" if reverse else "") if p)


@wheelhouse_tool
def update_item(ref: str, status: str | None = None, title: str | None = None,
                body: str | None = None, note: str | None = None) -> str:
    """Change an item's status, title or body, and/or append a progress note to its thread.
    In a session the wheelhouse runs itself, this is how you declare a question open or
    answered after the person's message on it (the wheelhouse posts what your turn ends by
    saying as the reply). Finishing a task, dropping one or answering a question may also
    list what is still open: correct any of it that's finished."""
    ref = _store.resolve_ref(_sid, ref)
    _store.update_item(_sid, ref, status=status, title=title, body=body, note=note, declares=True)
    return f"{ref} updated" + (still_open() if status in FINISHING else "")


@wheelhouse_tool
def reply(ref: str, text: str, status: str | None = None) -> str:
    """Answer the person in an item's thread, every time a message from them arrives on that
    ref (a note records progress; a reply is part of the conversation). On a question,
    status is required: "open" if you are still waiting on the person (you answered their
    clarification, or need more), "answered" once their input lets you proceed. On a task
    or agent it is optional. In a session the wheelhouse runs itself (no tab), the wheelhouse
    posts what your turn ends by saying as the reply on the ref the person's message was on: don't repeat
    it here, set the status with update_item instead. A reply that finishes a task or
    answers a question may also list what is still open: correct any of it that's finished."""
    ref = _store.resolve_ref(_sid, ref)
    _store.reply(_sid, ref, text, status, by_session=True)
    return f"replied on {ref}" + (f", now {status}" if status else "") + (still_open() if status in FINISHING else "")


@wheelhouse_tool
def set_synopsis(text: str) -> str:
    """Two or three sentences on what this session is doing, shown in the wheelhouse's
    description of the session. Set it early; update it when the session's focus shifts."""
    _store.set_synopsis(_sid, text)
    return "synopsis set"


@wheelhouse_tool
def write_handoff(text: str) -> str:
    """Write this session's handoff: a short markdown note of what was done, decisions and
    why, open threads, and the next step, terse enough to read at a glance (16 KB at most).
    Each call replaces the last. The wheelhouse keeps it, shows it to the person as this
    session's handoff doc, and gives it back to you on resume and after compaction. Write it
    with this tool, never as a file. Call it when a wheelhouse message asks you to, and
    whenever your own instructions say to keep a handoff."""
    path = steps.write_handoff(_store, _sid, text)
    ref = _store.post_doc(_sid, "handoff", str(path), None, True)
    return f"handoff written ({ref})"


@wheelhouse_tool
def set_doc_dirs(paths: list[str]) -> str:
    """Where this repo keeps its design decisions (ADRs), when that isn't docs/adr: directories
    relative to the git root of your working directory, such as ["docs/decisions"], or in
    another git repo, such as a sibling docs repo (["../myproj-docs/decisions"], or an
    absolute path; from a working directory in no git repo, an absolute path or one relative
    to it, such as ["myproj-docs/decisions"]). The wheelhouse then lists the NNNN-*.md files
    in them instead of docs/adr's, for every session in this repo. Only directories you name are looked in
    (.plan/, say, only if named), never a repo's root itself, and none outside a git repo. An
    empty list goes back to docs/adr."""
    session = _store.session(_sid)
    if session is None:   # gone since the tool's own check: said as it says it (GONE_TEXT)
        raise SessionGone(_sid)
    dirs = docroots.checked(paths, session["cwd"])
    _store.set_doc_dirs(_sid, dirs or None)
    return f"decisions are looked for in {', '.join(dirs)}" if dirs else "decisions are looked for in docs/adr"


@wheelhouse_tool
def set_watchdog(minutes: int) -> str:
    """How long one of your subagents may go quiet before the wheelhouse flags it: minutes
    with nothing new in its transcript and no tool call in flight (a call in flight gets its
    own timeout plus a minute; one waiting on the person's approval, these minutes). 5 by
    default, 1 to 1440. When one goes quiet, you get a [wheelhouse] message naming it and its
    last action, so you can steer it with SendMessage or stop it and dispatch it again, and its
    agent item turns amber. Applies to every subagent of this session from now on."""
    _store.set_setting(watchdog.SETTING + _sid, str(watchdog.minutes(minutes)))
    return f"subagents are flagged after {minutes} min quiet"


@wheelhouse_tool
def quiet(minutes: int, why: str) -> str:
    """For a subagent: declare that you are about to go quiet on purpose for up to this many
    minutes (1 to 1440), say while a long simulation or build runs, so the wheelhouse doesn't
    flag you to the session that started you. why: one short line, shown if you overrun.
    Normal watching resumes when the period ends. The wheelhouse reads this call from your own
    transcript, so call it yourself, just before the quiet stretch; called from a main session
    it does nothing."""
    watchdog.minutes(minutes)
    if not why.strip():
        raise ValueError("why: say in a line what you are waiting on")
    return f"noted: quiet for up to {minutes} min"


HOSTED_TEXT = ("nothing to take: this session runs in the wheelhouse, so the person's messages "
               "arrive as your user turns")


def hosted_here(s) -> bool:
    """The session runs under its SDK host (not handed to a shell tab, whose monitor delivers).
    EXPERIMENTAL (features.py): SDK mode is not for use by anyone other than the author until
    Anthropic's terms are confirmed."""
    session = s.session(_sid)
    return session is not None and runner(session) == "sdk" and not session["shell"]


@wheelhouse_tool
def request_compact(keep: str) -> str:
    """Ask the wheelhouse to compact this session once your current turn ends, never during
    it, with `keep` as the compaction's instructions: what to carry through (open threads,
    decisions, files, the next step). For long autonomous runs whose context has grown large.
    Write your handoff first if your instructions keep one, then end your turn soon. Only in
    a session run inside the wheelhouse (SDK mode), not a terminal tab; one request at a time,
    and not again within 30 minutes of the last."""
    if not keep.strip():
        raise ValueError("keep must say what to carry through the compaction")
    if not hosted_here(_store):
        raise ValueError("request_compact works only in a session run inside the wheelhouse (SDK mode); "
                         "this one runs in a terminal tab, where the person can type /compact")
    _store.request_compact(_sid, keep.strip())
    return "compaction requested: it runs once this turn ends, with your keep text as its instructions"


MCP_NEEDY = ("needs-auth", "failed")   # host.MCP_ASK: the statuses a sign-in question is asked about


@wheelhouse_tool
def request_mcp_signin(server: str, why: str) -> str:
    """Ask the person to sign in to an MCP server your work needs: one Claude Code lists as
    requiring authentication, or one that has failed. `server` is its name as Claude Code
    gives it (claude.ai Slack, say), `why` one short line on what you need it for, shown at
    the top of the person's question. The wheelhouse posts that question with the sign-in
    link and closes it once the server is connected, when its tools work. Carry on with what
    you can meanwhile. Don't ask about a server you don't need. Only in a session run inside
    the wheelhouse (SDK mode), not a terminal tab, where the person uses /mcp."""
    if not why.strip():
        raise ValueError("why must say what you need the server for")
    if not hosted_here(_store):
        raise ValueError("request_mcp_signin works only in a session run inside the wheelhouse (SDK mode); "
                         "this one runs in a terminal tab, where the person can sign in with /mcp")
    servers = mcp_servers(_store.session(_sid))
    name = server.strip() if servers is None else mcp_named(server, servers)
    if name is None:
        needy = [n for n, s in servers.items() if s.get("status") in MCP_NEEDY]
        raise ValueError(f"no MCP server named {server!r}" +
                         (f"; these need signing in or have failed: {', '.join(needy)}" if needy else ""))
    if (servers or {}).get(name, {}).get("status") == "disabled":
        return f"{name} is disabled: the person turned it off, so carry on without it"
    if ref := _store.open_mcp_question(_sid, name):
        return f"already asked: {ref} is the person's question about {name}"
    _store.ask_mcp(_sid, "ask", name, why=why.strip())
    return (f"asked: unless {name} turns out not to need them, or they have closed a question about it "
            f"already, the person gets a question about it shortly, which closes once {name} is connected. "
            "Carry on with what you can")


def coordinated(m) -> bool:
    """A message the coordinator sent for the person (#413)."""
    return "kind" in m.keys() and m["kind"] == FROM_COORDINATOR


def author(m) -> str:
    """Who wrote a message in a thread: claude, person, or the coordinator for the person."""
    return "coordinator for person" if coordinated(m) else m["author"]


def by(m) -> str:
    """Said after a pending message's ref when the coordinator sent it: the person's own say nothing.
    Named as the monitor and the host name it (monitor.sender), so the labels match."""
    return f" from {monitor.sender(m, getpass.getuser())}:" if coordinated(m) else ""


@wheelhouse_tool
def get_input(ref: str | None = None, message_id: int | None = None) -> str:
    """Without arguments: the person's undelivered messages (marked delivered).
    With ref: that item's full body and thread (its messages count as delivered).
    With message_id: the full text of one message a notification cut short.
    In a session the wheelhouse runs itself (no tab), the person's messages arrive as your
    user turns: there this only reads an item's thread, and takes nothing."""
    s = _store
    hosted = hosted_here(s)
    if hosted and ref is None and message_id is None:
        return HOSTED_TEXT
    if message_id is not None:
        m = s.message(_sid, message_id)
        return f"[{m['item_ref'] or 'general'}]{by(m)} {redacted(m['body'])}" if m else f"no message {message_id}"
    if ref:
        ref = s.resolve_ref(_sid, ref)
        item = s.item(_sid, ref)
        if item is None:
            return f"no item {ref}"
        if not hosted:
            s.take_pending(_sid, ref)   # shown in the thread below, so the monitor mustn't repeat them
            s.settle_mcp_replies(_sid)   # a reply on an MCP question: noted, its code redacted, never acted on
        lines = [f"{ref} [{item['status']}] {item['title']}", item["body"], ""]
        # a tab session leaves out what the monitor has claimed and is printing right now. A
        # hosted one shows the person's every sent message, saying which reach it as a user
        # turn, so it neither acts on one twice nor misses one the host sent but hasn't marked
        for m in s.thread(_sid, ref, in_flight=hosted):
            if m["draft"]:
                continue
            via = ""
            if hosted and m["author"] == "person" and m["delivered_at"] is None:   # claimed: already passed on
                via = " (passed to you)" if m["claimed_at"] else " (reaches you as a user turn)"
            lines.append(f"{author(m)} @ {m['created_at']}{via}: {redacted(m['body'])}")
        return "\n".join(lines)
    msgs = s.take_pending(_sid)   # never a reply on an MCP question (Store.claim): settled instead
    s.settle_mcp_replies(_sid)
    return "\n\n".join(f"[{m['item_ref'] or 'general'}]{by(m)} {m['body']}" for m in msgs) or "nothing new"


@wheelhouse_tool
def list_items(include_closed: bool = False) -> str:
    """This session's items, one per line."""
    rows = [r for r in _store.items(_sid, include_closed=include_closed) if not wheelhouse_item(r["answer"])]
    return "\n".join(f"{r['ref']} [{r['status']}] {r['title']}" for r in rows) or "no items"


def stop_soon(s) -> bool:
    """Stop this session's Claude Code STOP_AFTER seconds from now, once the tool's result has
    reached its transcript: only if it is the registered process (s, the row read before it
    changed) and this server's parent, as in a tab. A host's session needs nothing: its host
    exits once the row is parked or gone, which stops its Claude Code. Whether it will."""
    if s is None or not s["claude_pid"] or s["claude_pid"] != os.getppid():
        return False
    timer = threading.Timer(STOP_AFTER, liveness.stop, (s["claude_pid"], s["claude_start"], s["boot_id"]))
    timer.daemon = True
    timer.start()
    return True


@wheelhouse_tool
def park_session(compact: bool = True, keep: str = "", reason: str = "") -> str:
    """Park this session: it stops once this turn ends, and shows dimmed at the foot of the
    wheelhouse's list until the person unparks it. Write your handoff notes into your items
    (and write_handoff, if your instructions keep one) first: this is the last thing you do.
    Call it when the wheelhouse asks you to park. Only in a session run inside the wheelhouse
    (SDK mode), also call it unasked once you have come to the end of the useful work and are
    only waiting on the person; never unasked in a terminal tab, where the person may be at
    the keyboard. In SDK mode, parking unasked compacts it first,
    once this turn ends, with `keep` as the compaction's instructions (what to carry through).
    compact=false parks it as it is, and needs `reason`, shown to the person: why compacting
    is undesirable (for example, you expect them to Stop & Forget it rather than carry on).
    Either way it stops once this turn ends. Answering the wheelhouse's park request, the
    person's choice decides, and these are ignored but for `keep`. In a terminal tab nothing
    compacts, and these are ignored."""
    s = _store.session(_sid)   # for stop_soon: the registered process, before parking
    hosted = hosted_here(_store)
    compacts = _store.park(_sid, compact, keep, reason, hosted=hosted)
    if not hosted:
        return "parked; this session stops in a moment" if stop_soon(s) else "parked"
    if compacts:
        return "parked; it is compacted once this turn ends, then stops: end your turn now"
    return "parked; this session stops once this turn ends: end your turn now"


@wheelhouse_tool
def end_session() -> str:
    """Forget this session: deletes all of its wheelhouse data, and it stops a moment after
    this returns. If your own instructions describe anything to do when a
    session ends, do it before calling this: this is the last thing you do. Refused while
    the wheelhouse is busy with another operation on this session (parking, compacting):
    call it again once that has finished."""
    s = _store.session(_sid)
    _store.end_session(_sid)
    return ("forgotten; wheelhouse data deleted; this session stops in a moment" if stop_soon(s)
            else "forgotten; wheelhouse data deleted")


NOT_COORDINATOR = "only the coordinator session has this tool"
MAX_ITEMS = 200            # list_all_items' lines at most
MAX_CONVERSATION = 40_000  # read_conversation's characters at most: the newest kept
NOT_PERMISSIONS = ("a permission prompt is never answered by a message: once the person has answered your question "
                   "about it, call answer_permission")


def coordinator_tool(fn):
    """Register a tool for the coordinator alone (#413, .plan/coordinator.md): refused for any
    other session, and not listed to one (main removes it)."""
    @functools.wraps(fn)
    def checked(*args, **kwargs):
        if not is_coordinator(_store.session(_sid)):
            raise ValueError(NOT_COORDINATOR)
        return fn(*args, **kwargs)
    COORDINATOR_TOOLS.append(fn.__name__)
    return wheelhouse_tool(checked)


def others() -> list:
    """Every session but this one (the coordinator), in the store's order."""
    return [s for s in _store.sessions() if s["id"] != _sid]


def named(session: str):
    """Another session by its name, its id or the start of its id: ValueError naming the
    candidates when none or several match."""
    rows, key = others(), session.strip()
    for match in (lambda s: s["id"] == key, lambda s: hub.display_name(s) == key,
                  lambda s: hub.display_name(s).lower() == key.lower(), lambda s: key and s["id"].startswith(key)):
        found = [s for s in rows if match(s)]
        if len(found) == 1:
            return found[0]
        if found:
            raise ValueError(f"{session!r} names several sessions: "
                             + ", ".join(f"{hub.display_name(s)} ({s['id'][:8]})" for s in found))
    raise ValueError(f"no other session named {session!r}: list_sessions gives their names")


def state_of(s) -> str:
    """A session's state as the coordinator reads it: running, idle, parked or dead."""
    if s["parked"]:
        return "parked"
    if liveness.status(s) == "dead":
        return "dead"
    return "running" if hub.working(s) else "idle"


@coordinator_tool
def list_sessions() -> str:
    """Coordinator only. Every other session, one per line: its name, id, state (running,
    idle, parked or dead), working directory, open questions waiting on the person, running
    tasks, and its synopsis."""
    lines = [f"{hub.display_name(s)} ({s['id'][:8]}) [{state_of(s)}] {s['cwd']}; {s['open_questions']} open "
             f"question(s), {s['running']} running; {s['synopsis'] or 'no synopsis'}" for s in others()]
    return "\n".join(lines) or "no other sessions"


def since_time(since: str | None) -> datetime | None:
    if not since:
        return None
    try:
        at = datetime.fromisoformat(since.strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"since must be an ISO time in UTC, such as 2026-12-12T11:20:00Z, not {since!r}") from e
    if at.tzinfo is None:
        raise ValueError(f"since must say its zone, such as 2026-12-12T11:20:00Z, not {since!r}")
    return at


@coordinator_tool
def list_all_items(since: str | None = None) -> str:
    """Coordinator only. What is in the person's inbox from every other session, newest change
    first, one per line: its session's name, ref, kind, status and title. Never what they have
    deleted, dismissed or finished with (a merged PR, an answered question, a read doc). since: an
    ISO time in UTC (2026-12-12T11:20:00Z) to list only items changed after it. At most
    MAX_ITEMS lines, saying how many more there are."""
    after = since_time(since)
    busy = _store.awaiting() | {(m["session_id"], m["item_ref"]) for m in _store.drafts()}
    rows = sorted((r for r in _store.all_items() if r["session_id"] != _sid and not wheelhouse_item(r["answer"])
                   and standing(r, busy) == "active"   # the inbox's own rule: never settled or finished
                   and (after is None or datetime.fromisoformat(r["updated_at"]) > after)),
                  key=lambda r: (r["updated_at"], r["id"]), reverse=True)
    if not rows:
        return "no open items" + (f" changed since {since}" if since else "")
    names = {s["id"]: hub.display_name(s) for s in others()}
    lines = [hub.item_line(names.get(r["session_id"], r["session_id"][:8]), r) for r in rows[:MAX_ITEMS]]
    if len(rows) > MAX_ITEMS:
        lines.append(f"... and {len(rows) - MAX_ITEMS} older: pass since to see fewer")
    return "\n".join(lines)


@coordinator_tool
def read_item(session: str, ref: str) -> str:
    """Coordinator only. One item of another session: its body and its thread. session: its
    name or id."""
    s = named(session)
    ref = _store.resolve_ref(s["id"], ref)
    item = _store.item(s["id"], ref)
    if item is None or wheelhouse_item(item["answer"]):
        return f"no item {ref} in {hub.display_name(s)}"
    lines = [f"{hub.display_name(s)} {ref} {item['kind']} [{item['status']}] {item['title']}", item["body"], ""]
    lines += [f"{author(m)} @ {m['created_at']}: {redacted(m['body'])}"
              for m in _store.thread(s["id"], ref, in_flight=False)]
    return "\n".join(lines)


@coordinator_tool
def read_conversation(session: str, turns: int = 10) -> str:
    """Coordinator only. The last turns of another session's conversation, as text: each of
    the person's messages and what followed it, tool calls as one line each. session: its
    name or id; turns: 1 to 50."""
    s = named(session)
    if not 1 <= turns <= 50:
        raise ValueError("turns must be 1 to 50")
    path = transcript.locate(s["id"])
    if path is None:
        return f"{hub.display_name(s)} has no conversation yet"
    entries = transcript.entries(transcript.tail_records(path), limit=None)
    starts = [i for i, e in enumerate(entries) if e.who == "you"]
    entries = entries[starts[-turns]:] if len(starts) >= turns else entries
    text = "\n\n".join(f"{e.who} @ {e.at}: {e.text}" for e in entries)
    if len(text) > MAX_CONVERSATION:   # the newest kept: an autonomous session's turns can run to megabytes
        text = f"[cut to its last {MAX_CONVERSATION} characters: ask for fewer turns]\n\n" + text[-MAX_CONVERSATION:]
    return text or f"{hub.display_name(s)} has said nothing yet"


@coordinator_tool
def send(session: str, text: str, ref: str = "", now: bool = True) -> str:
    """Coordinator only. Send another session a message for the person, on one of its items
    (ref) or in general (no ref). It arrives as `[wheelhouse] from coordinator for <the
    person>`, and carries their authority: send only what the person asked you to send. By
    default (now=true) it goes at once, whatever the session's send mode: held while it
    compacts, and waiting while it is parked or not running. now=false leaves it to the
    session's send mode, as the person's own words go: into its queue in Queued mode, for the
    person or your send_queue to send. session: its name or id."""
    if not text.strip():
        raise ValueError("text must say something")
    s = named(session)
    ref = _store.resolve_ref(s["id"], ref) if ref else None
    item = _store.item(s["id"], ref) if ref else None
    if ref and item is None:
        raise ValueError(f"no item {ref} in {hub.display_name(s)}")
    if item is not None and item["kind"] == "permission":
        raise ValueError(NOT_PERMISSIONS)
    try:
        how = hub.send_or_queue(_store, s["id"], ref, text.strip(), now=now, kind=FROM_COORDINATOR)
    except SessionGone as e:   # the target's, not this session's: GONE_TEXT would say this one had gone
        raise ValueError(f"{hub.display_name(s)} has been forgotten meanwhile") from e
    where = f"{hub.display_name(s)} on {ref}" if ref else hub.display_name(s)
    resting = state_of(s) in ("parked", "dead")
    if how == "queued":
        if now:   # refused as busy: an operation under way (hub.send_or_queue)
            return f"queued for {where}: it is busy, so it goes once that operation ends"
        return f"queued for {where}: it goes when its queue is sent (send_queue, or the person's Send)" + (
            f" ({state_of(s)}: sending wakes it)" if resting else "")
    return f"sent to {where}" + (f", which is {state_of(s)}: it reads it once it runs again" if resting else "")


@coordinator_tool
def send_queue(session: str) -> str:
    """Coordinator only. Send another session's whole queue at once, as the person's Send
    button does: their own queued drafts and any messages you queued (send with now=false).
    Send it only when the person asked for it, or when it holds only what you queued. One
    that isn't running keeps its queue: the person relaunches or unparks it. session: its
    name or id."""
    s = named(session)
    try:
        done = hub.send_queue(_store, s["id"], liveness.status(s) == "dead")
    except SessionGone as e:
        raise ValueError(f"{hub.display_name(s)} has been forgotten meanwhile") from e
    except Refused as e:   # busy: an operation under way
        return str(e)
    return "; ".join(e.text for e in done.notices) or "nothing queued for that session"


def asked_by(asked: int, what: str = "close"):
    """close_session's, park_sessions' and answer_permission's check: asked is the id of the person's own message in
    this (the coordinator's) session, sent in their own words (Store.person_said's rule): never
    on a command item, where a run's output goes as the person's (quickshell, #257). The message,
    or ValueError saying what's wrong."""
    m = _store.message(_sid, asked)
    on = m is not None and m["item_ref"] and _store.item(_sid, m["item_ref"])
    if m is None or m["kind"] is not None or (on and on["kind"] == "command"):
        raise ValueError(f"asked must be the id of the person's own message in your session asking for this "
                         f"{what}; {asked} isn't one")
    return m


VERB = {"end": "stop & forget", "park": "park"}   # act_on's lines, by request


def act_on(s, what: str, compact: bool = False) -> str:
    """close_session (what "end", as Stop & Forget) or park_sessions (what "park", as Park) for
    one session: what happened, in a line. A running one is asked, as Hub.ask asks it, so it
    runs its own steps first; one not running is forgotten or parked at once (hub.force)."""
    name, verb = hub.display_name(s), VERB[what]
    if hub.requested(s) == what:
        return f"{name}: already asked to {verb}"
    try:
        if liveness.status(s) in hub.RUNNING:
            if compact and (runner(s) != "sdk" or s["shell"]):   # as Hub.ask: compaction isn't offered there
                return f"{name}: runs in a terminal tab, where compaction isn't offered: park it without compact"
            _store.request(s["id"], what, compact, cycle=not hub.needs_relaunch(s))   # as Hub.ask
            return f"{name}: asked to {verb}" + (", then compact" if compact else "")
        if what == "park" and s["parked"]:
            return f"{name}: parked already"
        done = hub.force(_store, s["id"], what)
    except SessionGone:
        return f"{name}: forgotten already"
    except Refused as e:   # busy: an operation under way
        return f"{name}: {e}"
    if not done.ok:
        return f"{name}: " + "; ".join(e.text for e in done.notices)
    return f"{name}: {'forgotten' if what == 'end' else 'parked'} ({state_of(s)}: nothing to stop)"


def targets(sessions: list[str], asked: int, what: str, noun: str | None = None) -> list:
    """The sessions a control acts on (close_session, park_sessions and the rest), each named
    once: asked checked (asked_by, for the noun, else what), and every name resolved before any
    is acted on. Never the coordinator itself."""
    asked_by(asked, noun or what)
    if not sessions:
        raise ValueError("sessions must name at least one session")
    me = _store.session(_sid)   # named() never finds it: say why rather than "no other session"
    if any(n.strip() in (_sid, hub.display_name(me)) or (len(n.strip()) >= 8 and _sid.startswith(n.strip()))
           for n in sessions):
        raise ValueError(f"you can't {what} yourself: the person does that for the coordinator")
    return list({s["id"]: s for s in map(named, sessions)}.values())


@coordinator_tool
def close_session(sessions: list[str], asked: int) -> str:
    """Coordinator only. Close other sessions the person asked you to close, as their Stop &
    Forget does: a running session is asked to stop & forget, so it runs its own session-end
    steps first; one not running (parked or dead) is forgotten at once. Only those the person
    named. sessions: each one's name or id. asked: the id of the person's own message in your
    session that asked for this: its header says `(message N)`. One line per session."""
    return "\n".join(act_on(s, "end") for s in targets(sessions, asked, "close"))


@coordinator_tool
def park_sessions(sessions: list[str], asked: int, compact: bool = False) -> str:
    """Coordinator only. Park other sessions the person asked you to park, as their Park
    button does: a running session is asked to park, so it runs its own park steps first;
    one not running is parked at once; one parked already is left. Only those the person
    named. sessions: each one's name or id. asked: the id of the person's own message in your
    session that asked for this: its header says `(message N)`. compact: true to have each
    running one compact once parked, only if the person asked for that (never for a terminal
    tab's). One line per session."""
    return "\n".join(act_on(s, "park", compact) for s in targets(sessions, asked, "park"))


NOT_TAB = "{name} would come back in a terminal tab: the person unparks it"


def opener(sid: str, restore: bool = False, may_tab: bool = False, elsewhere: str | None = None):
    """hub.open_session for the coordinator's launches, never a tab (#428), in SDK mode as its
    host passed it on (Host.mcp_env)."""
    return hub.open_session(_store, sid, features.sdk_enabled(), restore, may_tab, elsewhere)


@coordinator_tool
def create_session(name: str, directory: str, brief: str, asked: int, model: str = "", effort: str = "") -> str:
    """Coordinator only. Start a new session the person asked for, as their New session dialog
    does: in the wheelhouse (SDK-hosted), in directory, with brief as its first prompt. The
    brief is the person's request in their own words, quoted, plus only the context the session
    needs to act on it: nothing of your own about what it should cover or hand back. name: what
    it is called in the session list, taken by no other session (in any case), never the
    coordinator's. directory: an absolute path that exists; ~ is expanded. asked: the id of the
    person's own message in your session that asked for this: its header says `(message N)`.
    model and effort: only if the person said; the defaults otherwise. Says the new session's
    name and id, and the brief it was sent, verbatim, to show the person."""
    asked_by(asked, "new session")
    name, brief = " ".join(name.split()), brief.strip()
    if not name:
        raise ValueError("name must say what the session is called: the person finds it by that name")
    if name.lower() == COORDINATOR_NAME.lower():
        raise ValueError(f"{COORDINATOR_NAME} is the coordinator's own name: choose another")
    if not brief:
        raise ValueError("brief must give the person's request: it is the session's first prompt")
    cwd = os.path.expanduser(directory.strip())
    if not os.path.isabs(cwd):
        raise ValueError(f"directory must be an absolute path, such as ~/projects/repo, not {directory!r}")
    if not os.path.isdir(cwd):
        raise ValueError(f"no such directory: {cwd}")
    cwd = os.path.normpath(cwd)
    models.chosen(model or None, effort or None)   # ValueError naming the choices, before anything is made
    done = hub.new_session(_store, features.sdk_enabled(), opener, cwd, name, "", brief, "sdk",
                           model or None, effort or None, unique=True)
    said = "; ".join(e.text for e in done.notices)
    if done.sid is None:
        raise ValueError(f"no session was made: {said}")
    made = f"{name} ({done.sid[:8]}) in {cwd}"
    head = f"started {made}" if done.ok else f"made {made}, but it didn't start: {said}"
    return f"{head}\nits brief, as sent:\n{brief}"


def unpark_one(s) -> str:
    """unpark_sessions for one session, as the person's Unpark: one parked and not running comes
    back where it left off, hosted; one parked but running (an old park) is only marked unparked."""
    name = hub.display_name(s)
    if not s["parked"]:
        return f"{name}: not parked ({state_of(s)})"
    try:
        if liveness.status(s) in hub.RUNNING:
            _store.check_busy(s["id"], "unpark")   # as Hub.unpark
            _store.set_parked(s["id"], False)
            return f"{name}: unparked (it was running)"
        done = hub.relaunch(_store, s["id"], opener, may_tab=False, elsewhere=NOT_TAB.format(name=name))
    except SessionGone:
        return f"{name}: forgotten already"
    except Refused as e:   # busy: an operation under way
        return f"{name}: {e}"
    said = "; ".join(e.text for e in done.notices)
    return f"{name}: unparked, starting again" if done.ok else f"{name}: {said}"


@coordinator_tool
def unpark_sessions(sessions: list[str], asked: int) -> str:
    """Coordinator only. Unpark other sessions the person asked you to unpark, as their Unpark
    button does: each comes back where it left off, in the wheelhouse, and reads what was sent
    to it meanwhile. Unpark one before you send to it: send and send_queue to a parked session
    only wait. Only those the person named. sessions: each one's name or id. asked: the id of
    the person's own message in your session that asked for this: its header says `(message
    N)`. One line per session."""
    return "\n".join(unpark_one(s) for s in targets(sessions, asked, "unpark"))


# The person's other controls on a session (#428): each as its button does, through the hub's
# own code, and only with the id of the person's own message asking for it

def one(session: str, asked: int, what: str, noun: str | None = None):
    """The one session a control acts on: asked checked, never the coordinator itself (targets)."""
    return targets([session], asked, what, noun)[0]


def told(s, done, unchanged: str) -> str:
    """What a control did to s, in a line: the hub's notices, else unchanged."""
    said = "; ".join(e.text for e in done.notices)
    name = hub.display_name(s)
    return said if said.startswith(name) else f"{name}: {said or unchanged or 'nothing to do'}"


def relaunch_one(s, compact_first: bool | None = None) -> str:
    """relaunch_sessions for one session, as the person's Relaunch: one not running comes back
    where it left off, hosted; a running host is stopped and the daemon starts it again
    (hub.stop_host), compacted first if the person said (hub.compact_then_relaunch), and asked
    which when its context is past hub.COMPACT_FIRST_TOKENS, as Relaunch's dialog asks; a
    parked one is unparked (Unpark, its Relaunch). Never into a tab."""
    name = hub.display_name(s)
    if s["parked"]:
        return unpark_one(s)
    status, gone = liveness.status(s), NOT_TAB.format(name=name).replace("unparks", "relaunches")
    try:
        if s["id"] in _store.relaunches():
            return f"{name}: already relaunching"
        if status == "starting":
            return f"{name}: still starting: relaunch it once it's running"
        if status in hub.RUNNING:
            if runner(s) != "sdk" or s["shell"]:
                return f"{name}: runs in a terminal tab: the person relaunches it"
            if hub.working(s):
                return (f"{name}: mid-turn, and relaunching now loses that turn: ask the person, and if they "
                        "still want it, interrupt_session first")
            tokens = s["context_tokens"] or 0
            if compact_first is None and features.sdk_enabled() and tokens > hub.COMPACT_FIRST_TOKENS:
                return (f"{name}: its context is {tokens // 1000}k tokens, which a restart writes to the prompt "
                        "cache again whole: ask the person whether to compact first or relaunch now, and pass "
                        "compact_first as they say")
            host = (s["claude_pid"], s["claude_start"])
            if compact_first and not features.sdk_enabled():   # Relaunch never offers it out of SDK mode
                return f"{name}: compacting first isn't offered with SDK mode off: relaunch it now, if the person says"
            if compact_first:
                done = hub.compact_then_relaunch(_store, s["id"], host, opener, may_tab=False, elsewhere=gone)
                said = "; ".join(e.text for e in done.notices)
                if done.ok and said.endswith("compacting first (it's asked what to keep)"):
                    return f"{name}: compacting first (it's asked what to keep), then relaunching"
                return told(s, done, "")
            done = hub.stop_host(_store, s["id"], host, opener, may_tab=False, elsewhere=gone)
            return f"{name}: stopping its host, then starting it again" if done.ok else told(s, done, "")
        done = hub.relaunch(_store, s["id"], opener, may_tab=False, elsewhere=gone)
    except SessionGone:
        return f"{name}: forgotten already"
    except Refused as e:   # busy: an operation under way
        return f"{name}: {e}"
    return f"{name}: starting again" if done.ok else told(s, done, "")


@coordinator_tool
def relaunch_sessions(sessions: list[str], asked: int, compact_first: bool | None = None) -> str:
    """Coordinator only. Relaunch other sessions the person asked you to relaunch, as their
    Relaunch button does: one not running comes back where it left off, in the wheelhouse; a
    running one's host is stopped and started again on the same conversation; a parked one is
    unparked. Refused for one mid-turn (that turn would be lost: ask the person) and one in a
    terminal tab. A running one with a large context is refused unless compact_first says
    which the person chose: true to compact it first, false to relaunch it now. Set
    compact_first only from the person's own words, never by your own choice. Only those the
    person named. sessions: each one's name or id. asked: the id of the person's own message
    in your session that asked for this: its header says `(message N)`. One line per session."""
    return "\n".join(relaunch_one(s, compact_first) for s in targets(sessions, asked, "relaunch"))


def ran(s, act) -> str:
    """A control's act on s, its refusals said: forgotten meanwhile, or busy (an operation under way)."""
    try:
        return act()
    except SessionGone:
        return f"{hub.display_name(s)}: forgotten already"
    except Refused as e:
        return f"{hub.display_name(s)}: {e}"


@coordinator_tool
def compact_session(session: str, asked: int, keep: str = "") -> str:
    """Coordinator only. Compact another session the person asked you to compact, as their
    Compact button does: only a session running in the wheelhouse. keep: what the person said
    to keep, in their words, if they said; otherwise the session is asked what to keep.
    session: its name or id. asked: the id of the person's own message in your session that
    asked for this: its header says `(message N)`."""
    s = one(session, asked, "compact", "compaction")
    return ran(s, lambda: told(s, hub.host_command(_store, s, "compact", liveness.status(s) in hub.RUNNING,
                                                     keep.strip() or None), ""))


@coordinator_tool
def interrupt_session(session: str, asked: int) -> str:
    """Coordinator only. Interrupt another session the person asked you to interrupt, as their
    Interrupt button does: its turn stops, as Esc does in Claude Code, or a park, forget or
    relaunch under way is called off. Only a session run in the wheelhouse. session: its name
    or id. asked: the id of the person's own message in your session that asked for this: its
    header says `(message N)`."""
    s = one(session, asked, "interrupt")
    if not hub.hosted_now(s) and not (runner(s) == "sdk" and operating(s)):   # as the button's state
        return f"{hub.display_name(s)}: isn't running in the wheelhouse: nothing to interrupt"
    return ran(s, lambda: told(s, hub.host_command(_store, s, "interrupt", True), ""))


def new_name(name: str) -> str:
    """A name the coordinator gives a session: spaces collapsed, never empty or the coordinator's."""
    name = " ".join(name.split())
    if not name:
        raise ValueError("name must say what the session is called: the person finds it by that name")
    if name.lower() == COORDINATOR_NAME.lower():
        raise ValueError(f"{COORDINATOR_NAME} is the coordinator's own name: choose another")
    return name


@coordinator_tool
def rename_session(session: str, name: str, asked: int) -> str:
    """Coordinator only. Rename another session as the person asked, as their Rename does:
    only a running session. name: the person's, taken by no other session (in any case), never the coordinator's.
    session: its name or id. asked: the id of the person's own message in your session that
    asked for this: its header says `(message N)`."""
    s = one(session, asked, "rename")
    name = new_name(name)
    if hub.state(liveness.status(s), s["parked"]) != "active":   # as Rename's button, on a running session only
        return f"{hub.display_name(s)}: isn't running: the person renames a session only while it runs"
    return ran(s, lambda: told(s, hub.rename(_store, s, name, unique=True), f"named {name} already"))


SEND_MODES = ("immediate", "queued")


@coordinator_tool
def set_send_mode(session: str, mode: str, asked: int) -> str:
    """Coordinator only. Set another session's send mode as the person asked, as their Mode
    button does: immediate (the person's answers go as they submit them) or queued (they wait
    for Send). session: its name or id. asked: the id of the person's own message in your
    session that asked for this: its header says `(message N)`."""
    if mode not in SEND_MODES:
        raise ValueError(f"mode must be immediate or queued, not {mode!r}")
    s = one(session, asked, "set the send mode of", "send mode")
    name = hub.display_name(s)
    if liveness.status(s) in hub.RUNNING and not can_queue(s):   # as Mode's "Can't queue: relaunch"
        return f"{name}: runs code that sends every answer at once: relaunch it to choose its mode"
    if send_mode(s) == mode:
        return f"{name}: {mode} already"
    return ran(s, lambda: told(s, hub.set_mode(_store, s, mode), ""))


def choose(session: str, asked: int, what: str, value: str) -> str:
    """set_model's and set_effort's shared path: checked against models.py, then the hub's choose."""
    s = one(session, asked, f"set the {what} of", f"{what} change")
    models.check_model(value, models.own(s)) if what == "model" else models.check_effort(value)
    if runner(s) == "sdk" and s["shell"]:   # as Model's button, hidden while it is out in a shell tab
        return f"{hub.display_name(s)}: is out in a shell tab: type /{what} there, or set it once it is back"
    if runner(s) == "sdk" and not hub.hosted_now(s):   # as Model's button: a running host's only
        return f"{hub.display_name(s)}: isn't running in the wheelhouse: its {what} is set while it runs"
    return ran(s, lambda: told(s, hub.choose(_store, features.sdk_enabled(), s, what, value),
                               f"{models.name(value) or value} already"))


@coordinator_tool
def set_model(session: str, model: str, asked: int) -> str:
    """Coordinator only. Set another session's model as the person asked, as their model
    picker does: a session running in the wheelhouse takes it at once, and every launch after.
    Not a terminal tab's, nor one not running. model: one of the model ids the person can pick. session: its name or id. asked:
    the id of the person's own message in your session that asked for this: its header says
    `(message N)`."""
    return choose(session, asked, "model", model)


@coordinator_tool
def set_effort(session: str, effort: str, asked: int) -> str:
    """Coordinator only. Set another session's effort as the person asked, as their effort
    slider does: a session running in the wheelhouse takes it at once, and every launch after.
    Not a terminal tab's, nor one not running. effort: one of the levels the person can pick. session: its name or id. asked: the
    id of the person's own message in your session that asked for this: its header says
    `(message N)`."""
    return choose(session, asked, "effort", effort)


def fork_name(parent: str) -> str:
    """Fork's own name for a fork of parent, "<parent> (fork)", numbered "(fork 2)", "(fork 3)"
    and so on past those taken, so a second fork of the same session isn't refused."""
    names = (f"{parent} (fork{f' {n}' if n > 1 else ''})" for n in range(1, 1000))
    return next(n for n in names if not _store.name_taken(n))


@coordinator_tool
def fork_session(session: str, asked: int, name: str = "") -> str:
    """Coordinator only. Fork another session as the person asked, as their Fork does: a new
    session in the wheelhouse carrying on from its conversation, in the same directory, with
    its model and effort. No items move. name: the fork's, only if the person gave one,
    taken by no other session (in any case), never the coordinator's; otherwise "<its name>
    (fork)", as Fork names it, numbered "(fork 2)" and on when that is taken. session: its name or id. asked: the id of
    the person's own message in your session that asked for this: its header says `(message
    N)`. Says the fork's name and id."""
    s = one(session, asked, "fork")
    parent = hub.display_name(s)
    name = new_name(name) if name.strip() else fork_name(parent)
    sdk = features.sdk_enabled()
    if runner(s) != "sdk" or not sdk:
        return f"{parent}: runs in a terminal tab, so its fork would too: the person forks it"

    def act() -> str:
        done, plan = hub.fork_plan(_store, sdk, s["id"], [], None, may_tab=False, name=name, unique=True)
        if plan is None:
            return told(s, done, "")
        cwd, new, why = hub.fork_copy(_store, s["id"], plan)
        if why is not None:
            return f"{parent}: {why}"
        done = hub.fork_finish(_store, s["id"], plan, cwd, new)
        said = "; ".join(e.text for e in done.notices)
        return f"{said} ({done.sid[:8]})" if done.sid else said
    return ran(s, act)


@coordinator_tool
def reconnect_mcp(session: str, server: str, asked: int) -> str:
    """Coordinator only. Reconnect one of another session's MCP servers as the person asked, as
    the Reconnect in their MCP servers dialog does (a claude.ai connector reconnects in every
    hosted session that has it, as its sign-in is the account's). Only a session running in
    the wheelhouse. server: its name, as the session lists it. session: its name or id. asked:
    the id of the person's own message in your session that asked for this: its header says
    `(message N)`."""
    s = one(session, asked, "reconnect MCP servers of", "reconnect")
    servers = mcp_servers(s) or {}
    if server not in servers:
        raise ValueError(f"{hub.display_name(s)} has no MCP server {server!r}: it has "
                         + (", ".join(sorted(servers)) or "none"))
    return ran(s, lambda: told(s, hub.ask_mcp(_store, s, "reconnect", server), ""))


@coordinator_tool
def answer_permission(session: str, ref: str, decision: str, asked: int, message: str = "") -> str:
    """Coordinator only. Answer another session's permission prompt for the person, as their
    Allow, Always allow and Deny buttons do, once they have said which: in answer to your question
    about it, or in chat. decision: allow, always (allow, and keep the rule Claude Code offered:
    only when it offered one) or deny. asked: the id of the person's own message in your session
    that said so, written after the prompt was raised: its header says `(message N)`. message: with deny, what the session should do
    instead, if the person said. session: its name or id."""
    said = asked_by(asked, "answer")
    if decision not in PERMISSION_DECISIONS:
        raise ValueError(f"decision must be allow, always or deny, not {decision!r}")
    s, ref, item = other_item(session, ref)
    name = hub.display_name(s)
    if item["kind"] != "permission":
        raise ValueError(f"{name} {ref} is a {item['kind']}, not a permission prompt")
    gone = f"{name} {ref} was answered already ({{}}): close your question about it"
    if item["status"] != "open":
        raise ValueError(gone.format(item["status"]))
    # stamped to the second, and the coordinator hears of a prompt 2 seconds after at least: a reply never shares its second
    if datetime.fromisoformat(said["created_at"]) <= datetime.fromisoformat(item["created_at"]):
        raise ValueError(f"message {asked} was written before {name} raised {ref}, so it can't answer it: ask the "
                         "person about this prompt and cite their answer")
    if decision == "always" and item["answer"] != OFFERS_RULE:
        raise ValueError(f"Claude Code offered no rule to keep for {name} {ref}: allow or deny it")
    try:
        _store.answer_permission(s["id"], ref, decision, message.strip(), by=COORDINATOR)   # as Hub.answer_permission
    except KeyError:   # answered meanwhile
        raise ValueError(gone.format("meanwhile")) from None
    except SessionGone as e:
        raise ValueError(f"{name} has been forgotten meanwhile") from e
    return f"{name} {ref}: {'denied' if decision == 'deny' else 'allowed'}" + (
        ", and its rule kept" if decision == "always" else "")


def other_item(session: str, ref: str):
    """Another session's item, by its session's name or id and its ref: (session row, ref, item)."""
    s = named(session)
    ref = _store.resolve_ref(s["id"], ref)
    item = _store.item(s["id"], ref)
    if item is None or wheelhouse_item(item["answer"]):
        raise ValueError(f"no item {ref} in {hub.display_name(s)}")
    return s, ref, item


@coordinator_tool
def flag(session: str, ref: str, why: str) -> str:
    """Coordinator only. Put another session's item in your inbox, for the person to see: it
    shows there under its session's name, with why as its one-line reason. Answering, opening
    or deleting it there acts on that session's item. Flag again to change why. It leaves your
    inbox once the item is closed, dismissed or deleted. session: its name or id."""
    if not why.strip():
        raise ValueError("why must say, in one line, why the person needs to see it")
    s, ref, _ = other_item(session, ref)
    _store.flag(_sid, s["id"], ref, " ".join(why.split()))
    return f"flagged {hub.display_name(s)} {ref}"


@coordinator_tool
def unflag(session: str, ref: str) -> str:
    """Coordinator only. Take a flagged item out of your inbox. The item itself is left as it
    is. session: its name or id."""
    s = named(session)
    ref = _store.resolve_ref(s["id"], ref)
    if not _store.unflag(_sid, s["id"], ref):
        raise ValueError(f"{hub.display_name(s)} {ref} isn't flagged")
    return f"unflagged {hub.display_name(s)} {ref}"


def open_question(item) -> bool:
    """A question still waiting on the person's answer, which tidy never touches."""
    return item["kind"] == "question" and item["status"] == "open"


def approved_by(approval: str) -> str:
    """tidy's check: approval names one of this session's own questions, answered by the person
    (a message of theirs on it, not the coordinator's own word) and not yet used by a tidy. Its
    ref, or ValueError saying what's wrong."""
    how = "post a tidy-up question of your own, and call tidy once the person has answered it"
    if not approval.strip():
        raise ValueError(f"approval must be the ref of your tidy-up question: {how}")
    ref = _store.resolve_ref(_sid, approval.strip().lstrip("#"))
    item = _store.item(_sid, ref)
    if item is None or item["kind"] != "question" or wheelhouse_item(item["answer"]):
        raise ValueError(f"approval {ref} isn't one of your own questions: {how}")
    if item["status"] == "closed":
        raise ValueError(f"approval {ref} is closed: a tidy has used it, or it was never answered. {how}")
    if item["status"] != "answered":
        raise ValueError(f"approval {ref} is {item['status']}, not answered: wait for the person's answer")
    if not _store.person_said(_sid, ref):
        raise ValueError(f"approval {ref} has no answer from the person: wait for theirs")
    return ref


def tidy_skip(item, kin: list) -> str | None:
    """Why tidy leaves an item alone, None if it clears it: what Delete refuses (store.closable),
    what it would ask the person first (pinned, an open question, one under it), or nothing to do."""
    if item is None or wheelhouse_item(item["answer"]):
        return "no such item"
    if not closable(item):
        return f"a {item['status']} {item['kind']}: its status is its session's to set"
    if pinned(item):
        return "pinned"
    if open_question(item):
        return "an open question, waiting on the person"
    if any(map(open_question, kin)):
        return "an open question under it, waiting on the person"
    return "finished already" if standing(item) == "finished" else None


def clear(sid: str, refs: list[str], skip, unpin: bool = False) -> tuple[list, list[str]]:
    """Each of a session's refs cleared as the person's Delete clears it (hub.close_item, or
    hub.delete_family with its children), unless skip(item, kin) says why not: tidy's and
    remove_items'. unpin: a pinned one's pin cleared first, as Delete clears the pin it asks
    about, else it would still show (remove_items: skip has refused the person's own pins).
    (The rows cleared, as they stood; each one skipped, "T4 (why)")."""
    done, skipped = [], []
    rows = _store.items(sid)
    for given in dict.fromkeys(r.strip().lstrip("#") for r in refs if r.strip()):
        try:
            ref = _store.resolve_ref(sid, given)
        except ValueError as e:
            skipped.append(f"{given} ({e})")
            continue
        item = _store.item(sid, ref)
        kin = [] if item is None else family(rows, ref)
        why = skip(item, kin)
        if why is None:
            try:
                if unpin and pinned(item):
                    _store.set_pinned(sid, ref, False)
                if kin:
                    hub.delete_family(_store, sid, ref)
                else:
                    hub.close_item(_store, sid, ref, True)
                done.append(item)
                continue
            except (KeyError, ValueError) as e:
                why = e.args[0] if e.args else str(e)
        skipped.append(f"{ref} ({why})")
    return done, skipped


def tidy_one(s, refs: list[str]) -> tuple[str, int]:
    """tidy for one session: what it cleared and what it skipped, and why, and how many it cleared."""
    done, skipped = clear(s["id"], refs, tidy_skip)
    name, done = hub.display_name(s), [r["ref"] for r in done]
    return "; ".join(part for part in (f"tidied {len(done)} in {name}: {', '.join(done)}" if done
                                       else f"tidied nothing in {name}",
                                       f"skipped {', '.join(skipped)}" if skipped else "") if part), len(done)


@coordinator_tool
def tidy(items: dict[str, list[str]], approval: str) -> str:
    """Coordinator only. Clear items from other sessions' inboxes, exactly as the person's Delete
    key does: a settled task or subagent, a doc or PR dismissed, a question or decision closed,
    an item's children with it. items: each session's name or id, with the refs of its items to
    clear, only those in the groups the person approved. approval: the ref of your own tidy-up
    question, which the person must have answered. It is used once: once tidy has cleared
    anything it closes it, so the next tidy needs a fresh yes. Never touched, and listed as skipped: a pinned item, a question still
    open, one with an open question under it, and a task or subagent not yet settled."""
    ref = approved_by(approval)
    if not items:
        raise ValueError("items must name a session and its refs to clear")
    targets = [(named(session), refs) for session, refs in items.items()]   # every name checked before any clears
    said, cleared = zip(*[tidy_one(s, refs) for s, refs in targets])
    if not sum(cleared):   # a no-op spends no yes
        return "\n".join(said) + f"\n{ref} kept: nothing was cleared"
    _store.update_item(_sid, ref, status="closed")
    return "\n".join(said) + f"\n{ref} closed: a next tidy needs a fresh yes"


def _heartbeat() -> None:
    store = Store(_store.path)   # own connection: this runs on another thread
    while True:
        time.sleep(HEARTBEAT_SECONDS)
        try:
            store.heartbeat(_sid)
        except Exception:
            pass   # a missed beat only risks a 'stalled' hint


def main() -> None:
    global _store, _sid
    _sid = os.environ["WHEELHOUSE_SESSION_ID"]
    _store = Store()
    _store.heartbeat(_sid)
    _store.mark_mcp(_sid, os.getpid(), fingerprint.code())
    if not is_coordinator(_store.session(_sid)):   # the role is fixed at creation: listed only to the coordinator
        for name in COORDINATOR_TOOLS:
            server.remove_tool(name)
    threading.Thread(target=_heartbeat, daemon=True).start()
    server.run("stdio")
