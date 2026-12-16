"""A session's main conversation, read from its Claude Code transcript for the inbox's
session view.

Claude Code appends one JSON record per line to ~/.claude/projects/<project>/<id>.jsonl as
the conversation happens. The view shows the person's prompts, their general messages sent
from the wheelhouse and Claude's text in full, each tool call as one line, and nothing else:
no tool results, thinking, subagent (sidechain) records or bookkeeping. A session's is read
from its end, a page of what the view shows at a time (read_back), past the records it never
shows (pane_record): a compaction's reload after it, and the like. What it appends later is
read alone (read_on), so a transcript of many megabytes costs the same as a short one. Scrolled
to its top, the view reads a page further back (Follower.older), through any compactions (#347).

What the inbox already shows elsewhere is left out too: answers on an item (its thread
holds them), the wheelhouse's own notices and the default opening prompt (a ticket line
before it stays), and Claude's wheelhouse tool calls (posting, replying, synopsis). A
general message keeps its words without the `[wheelhouse] from <person> (general):`
prefix, and one a notification cut short is shown whole, from the wheelhouse's copy.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .store import FROM_COORDINATOR

PROJECTS = Path.home() / ".claude/projects"
TAIL_BYTES = 1024 * 1024   # read from the end; older turns are left out
MAX_ENTRIES = 80
# a compaction's notes turn (#287): the host's ask for notes (host.KEEP_ASK, a test pins the two
# together) carries the cycle's id in its tag; the reply's block ends with the closing tag
KEEP_ASKED = re.compile(r'with the line <keep id="[0-9a-f]+"> before them')
KEEP_CLOSED = re.compile(r"^[ \t]*</keep>[ \t]*$", re.MULTILINE)
TOOL_WIDTH = 90
# tools that stop the session until the person answers in its tab. Their call is written
# before the answer, so a call with no result yet means the session is waiting. Permission
# prompts leave no trace in the transcript and can't be seen this way.
ASKS_IN_TAB = {"AskUserQuestion": "a question", "ExitPlanMode": "a plan to approve"}
EVENT = re.compile(r"<event>(.*?)</event>", re.S)
# the opening prompt of a session started without a brief (launch.opening_prompt)
NO_BRIEF = "Session started from the wheelhouse. Wait for instructions."
# Claude's calls to the wheelhouse's own MCP tools, however the server is named
WHEELHOUSE_TOOL = re.compile(r"^mcp__(?:.*_)?wheelhouse__")
# One message from the person as the wheelhouse delivers it: "from <person> on Q1:" or "from
# <person> (general):" heads each one. A host types them as a user turn, a block each; a tab
# session's monitor prints them as one notification line, a batch "from <person>, 3 answers:"
# with blocks split by " ‖ " and each message's newlines flattened to " ⏎ ".
# One the coordinator sent for the person (#413) says "from coordinator for <person>"; a batch
# mixing theirs and the person's has no sender in its head, and one before each block instead.
# The coordinator's host gives each of the person's own its id, "(general) (message 7):"
# (host.format_turn's ids, #416): its prompts are the person's words all the same (#429).
BATCH = re.compile(r"\[wheelhouse\] (?:from (coordinator for )?\S+, )?\d+ answers: ")
FROM = re.compile(r"(?:(?:\[wheelhouse\] )?from (coordinator for )?\S+ )?(on \S+|\(general\))(?: \(message \d+\))?:\s")
# heads a general message the coordinator sent, in the conversation, so the person tells it from their own
COORDINATOR_MARK = "_from the coordinator, for you_\n\n"


def marked(body: str, kind: str | None) -> str:
    """A general message's text as the conversation shows it: the coordinator's marked."""
    return COORDINATOR_MARK + body if kind == FROM_COORDINATOR else body
CUT = re.compile(r"\[cut short, full text: get_input\(message_id=(\d+)\)\] ")
CUT_MARK = " [cut short]"   # a message shown as it arrived, cut, when its full text has gone
# a subagent's own tool for handing its result back to the session that started it: its
# message is the result, shown whole as its reply, not cut to a tool line
HANDBACK = "SubagentHandback"
# the opening prompt of a session started with a ticket and no brief (launch.opening_prompt)
OPENING = re.compile(r"(?:Ticket: [^\n]*\n\n)?" + re.escape(NO_BRIEF))
# a fork subagent's prompt: Claude Code's standing rules for forks wrapped round it, then the
# directive its session gave it
FORK = re.compile(r"<fork-boilerplate>.*?</fork-boilerplate>\s*(?:Your directive:\s*)?", re.S)
# a skill run as a subagent: its first turn is the skill itself (meta), what it was asked last
SKILL_ARGS = "\n\nARGUMENTS: "
# and where it lives, its name the folder's: what it shows as when it was asked nothing
SKILL_BASE = re.compile(r"^Base directory for this skill: (.+)$", re.M)
# a prompt that reached the session mid-turn: Claude Code folds it into the running turn as an
# attachment of this type, not a user record of its own (its commandMode is the origin)
QUEUED = "queued_command"
# stands in the tail for a newest record too large to read within it (tail_records)
OVERSIZE = "wheelhouse-oversize"
# a session's conversation, read a page at a time from its end (read_back, #347): a page is
# the records of PAGE things said (says), read CHUNK bytes at a time, and never more than SCAN
# bytes however little of them shows. A record longer than LINE_MAX is left out
PAGE = MAX_ENTRIES
CHUNK = 1 << 16
SCAN = 8 << 20
LINE_MAX = 1 << 20
MARK = 256
# heads a conversation with more before it, read once it's scrolled to its top (#347)
OLDER = "_Earlier turns load as you scroll up._"
# the most pages before its last a conversation is read back to (#347): at up to SCAN bytes a
# page, a cap on what one request can make the daemon read and hold, not the whole of a huge
# transcript. There, BEYOND heads it instead of OLDER, naming the transcript's file
MAX_OLDER = 100
BEYOND = "_Older turns are in the transcript:_ `{path}`"


@dataclass
class Entry:
    who: str     # you | claude | tool | note | stage | crew | dock (a compaction's, #244, #287) | crash (#381)
    text: str
    at: str = ""  # ISO timestamp, UTC


def project_folder(cwd: str) -> str:
    """How Claude Code names a project's transcript folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def locate(sid: str, projects: Path | None = None) -> Path | None:
    return next((projects or PROJECTS).glob(f"*/{sid}.jsonl"), None)


def live_cwd(sid: str, projects: Path | None = None) -> str | None:
    """Where a session works now (#257): the cwd of the newest record in its transcript that
    has one, since a session that cds into a worktree works there. None without a transcript
    or a record naming one."""
    path = locate(sid, projects)
    if path is None:
        return None
    return next((rec["cwd"] for rec in reversed(tail_records(path))   # never a subagent's (sidechain)
                 if isinstance(rec.get("cwd"), str) and rec["cwd"]), None)


def tail_records(path: Path, limit: int | None = None, sidechain: bool = False) -> list[dict]:
    """The last records of a transcript, in its last limit bytes (TAIL_BYTES). A session's
    leaves out its subagents' (sidechain) records; a subagent's own transcript is nothing
    but, so sidechain keeps them."""
    limit = limit or TAIL_BYTES
    with open(path, "rb") as f:
        size = f.seek(0, 2)
        start = max(0, size - limit)
        f.seek(max(0, start - 1))   # a byte early, to see whether the window starts a record
        data = f.read()
    # the newest record is larger than the window if none starts in it: no newline before its
    # last byte. Decided before the trim, so one still being written that does start in it isn't
    oversize = start and b"\n" not in data[:-1]
    if start:   # drop the record the window starts inside; one starting exactly at it is whole
        data = data[data.find(b"\n") + 1:] if b"\n" in data else b""
    recs = []
    for line in data.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and (sidechain or not rec.get("isSidechain")):
            recs.append(rec)
    if oversize:   # said so
        recs.append({"type": OVERSIZE})
    return recs


def pane_record(rec: dict) -> bool:
    """Whether a session's conversation reads a record (entries, held, waiting_in_tab): never
    its subagents' (sidechain), nor a compaction's reload after it (#347), the summary
    (isCompactSummary) and the attachments that restore its context (skills, tools,
    CLAUDE.md), nor Claude Code's bookkeeping (API requests, titles, modes)."""
    kind = rec.get("type")
    if rec.get("isSidechain"):
        return False
    if kind == "user":
        return not rec.get("isCompactSummary")
    if kind == "attachment":
        return (rec.get("attachment") or {}).get("type") == QUEUED
    return kind in ("assistant", "queue-operation", OVERSIZE) or \
        (kind == "system" and rec.get("subtype") == "compact_boundary")


def says(rec: dict) -> bool:
    """Whether a record the pane reads says something it shows: what a page counts (read_back).
    Near enough: a wheelhouse tool call or a notice counts, though left out."""
    kind, msg = rec.get("type"), rec.get("message") or {}
    if kind == "assistant":
        return any(isinstance(p, dict) and (p.get("type") == "tool_use" or p.get("type") == "text" and p.get("text", "").strip())
                   for p in msg.get("content") or [])
    if kind == "user":
        return not rec.get("isMeta") and bool(_text(msg.get("content")).strip())
    return kind in ("system", "attachment", OVERSIZE)


def read_back(path: Path, end: int | None = None, want: int | None = None) -> tuple[list[dict], int, int]:
    """A page of a session's conversation (#347): the records it reads (pane_record) from
    before byte end (its end, None), back until want of them say something (says), the
    transcript's start, or SCAN bytes. And where that is, and where the whole records end: a
    record still being written isn't, nor read till it is. A record longer than LINE_MAX is
    left out, never held whole; the newest stands as OVERSIZE (tail_records)."""
    recs, said, buf, whole, want = [], 0, b"", end, want or PAGE
    newest, big = end is None, False   # big: the newest record, read from the end, is too long
    with open(path, "rb") as f:
        top = pos = f.seek(0, 2) if end is None else end
        while pos > 0 and said < want and top - pos < SCAN:
            step = min(CHUNK, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            cut = len(buf)   # buf[cut:] is read: a line ends with its newline, or the file does
            while cut and said < want:
                j = buf.rfind(b"\n", 0, cut if whole is None else cut - 1)
                if j < 0 and pos:   # its start is further back
                    break
                line, cut = buf[j + 1:cut], j + 1
                if whole is None:   # after the last newline: a record still being written, if any
                    whole, big = pos + cut, big or len(line) > LINE_MAX
                    continue
                big, newest = big or newest and len(line) > LINE_MAX, False
                if len(line) > LINE_MAX:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:   # a record too long to hold, its start
                    continue
                if isinstance(rec, dict) and pane_record(rec):
                    recs.append(rec)
                    said += says(rec)
            buf = buf[:cut]
            if said < want and len(buf) > LINE_MAX:   # inside a record too long to hold: let go, its start left to fail as JSON
                big, buf = big or newest, b""
    if whole is None:   # no newline read: all of it one record still being written
        whole = top
    if big:
        recs.insert(0, {"type": OVERSIZE})
    return recs[::-1], pos + len(buf), whole


def read_on(path: Path, start: int) -> tuple[list[dict], int]:
    """The records a session's conversation reads (pane_record) appended from byte start, and
    where the whole ones end (#347). A record longer than LINE_MAX is left out."""
    recs = []
    with open(path, "rb") as f:
        f.seek(start)
        for line in f:
            if not line.endswith(b"\n"):   # still being written: read once it's whole
                break
            start += len(line)
            if len(line) > LINE_MAX:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and pane_record(rec):
                recs.append(rec)
    return recs, start


def mark_at(path: Path, end: int) -> bytes:
    """The MARK bytes before end: unchanged, a file's only been appended to since (Follower.load)."""
    with open(path, "rb") as f:
        f.seek(max(0, end - MARK))
        return f.read(min(end, MARK))


def prompt_record(path: Path) -> dict | None:
    """A subagent's prompt: its transcript's first user record, read from its start, past
    any of the wheelhouse's or Claude Code's own (meta) but a skill's. Records before it (a
    fork's reference to its session's history, and that session's own call starting it)
    aren't the subagent's."""
    with open(path, "rb") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("type") == "user" and \
                    (not rec.get("isMeta") or skill_run(rec)):
                return rec
    return None


def skill_run(rec: dict) -> bool:
    text = _text((rec.get("message") or {}).get("content"))
    return SKILL_ARGS in text or SKILL_BASE.search(text) is not None


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def general_text(text: str, full=None) -> str | None:
    """The person's general messages in what the wheelhouse delivered, prefixes stripped and
    newlines restored; None if it carried only answers on items or the wheelhouse's notices.
    One the monitor cut short is shown whole from full(message id), the wheelhouse's copy,
    or as it arrived and marked as cut if that has gone."""
    every = False   # a batch all from the coordinator says so once, in its head
    if batch := BATCH.match(text):   # a monitor line carrying several messages
        parts, every = text[batch.end():].split(" ‖ "), bool(batch.group(1))
    else:   # a host's turn, a block per message, or a monitor line carrying one
        parts = re.split(r"\n\n(?=\[wheelhouse\] )", text)
    kept = []
    for part in parts:
        head = FROM.match(part)
        if head and head.group(2) == "(general)":
            said = part[head.end():].strip()
            if cut := CUT.match(said):
                said = (full and full(int(cut.group(1)))) or said[cut.end():].replace(" ⏎ ", "\n") + CUT_MARK
            else:
                said = said.replace(" ⏎ ", "\n")
            kept.append(marked(said, FROM_COORDINATOR if every or head.group(1) else None))
    return "\n\n".join(kept) or None


def tool_line(name: str, args) -> str:
    args = args if isinstance(args, dict) else {}
    detail = next((args[k] for k in ("description", "command", "file_path", "pattern", "url", "query", "prompt")
                   if isinstance(args.get(k), str) and args[k].strip()), "")
    if not detail:
        detail = next((v for v in args.values() if isinstance(v, str) and v.strip()), "")
    line = f"{name}: {' '.join(detail.split())}" if detail else name
    return line if len(line) <= TOOL_WIDTH else line[:TOOL_WIDTH - 1] + "…"


def persons(text: str, origin: str | None, full=None) -> str | None:
    """What the person said in a prompt the session took (origin: how it came), as
    entries shows it; None for what isn't theirs to show here."""
    if origin == "task-notification" or text.startswith("<task-notification>"):
        event = EVENT.search(text)
        return general_text(event.group(1).strip(), full) if event else None
    if text.startswith("[wheelhouse]"):   # a host's turn: the person's messages, or a notice
        return general_text(text, full)
    if text and not text.startswith("<"):
        if OPENING.fullmatch(text):   # its ticket line stays; the default sentence goes
            text = text[:-len(NO_BRIEF)].strip()
        return text or None
    return None


class Notes:
    """A compaction's notes turn (#287), folded to one dim line as it's read: from the
    wheelhouse's ask for notes (KEEP_ASKED, the host's KEEP_ASK carrying the cycle's id) to the
    next prompt or the compaction, Claude's reply and tool calls counted, not shown."""

    def __init__(self, at: str):
        self.entry, self.lines, self.closed = Entry("note", "", at), 0, False
        self.say()

    def take(self, text: str) -> None:
        self.lines += sum(1 for line in text.splitlines() if line.strip())
        self.closed = self.closed or bool(KEEP_CLOSED.search(text))
        self.say()

    def say(self) -> None:
        verb = "wrote" if self.closed else "writing"
        self.entry.text = f"{verb} its notes for after compaction · {self.lines} line{'' if self.lines == 1 else 's'}"


def entries(recs: list[dict], full=None, agent: bool = False, limit: int | None = MAX_ENTRIES) -> list[Entry]:
    """full: the person's message by id, for one a notification cut short (general_text).
    agent: a subagent's transcript, whose fork prompt keeps its directive (FORK). A
    compaction's notes turn shows as one dim line (Notes). The last limit of them; all for None
    (a session's, whose page read_back sizes, #347)."""
    out, notes = [], None
    for rec in recs:
        kind, at = rec.get("type"), rec.get("timestamp", "")
        msg = rec.get("message") or {}
        if kind == "system" and rec.get("subtype") == "compact_boundary":
            notes = None
            out.append(Entry("note", "conversation compacted", at))
        elif kind == OVERSIZE:
            out.append(Entry("note", "a turn too large to show here", at))
        elif kind == "user" and not rec.get("isMeta"):
            if rec.get("isCompactSummary"):
                continue
            text = _text(msg.get("content")).strip()
            if not agent and KEEP_ASKED.search(text):
                notes = Notes(at)
                out.append(notes.entry)
                continue
            if text:   # a prompt, not a tool's result: the notes turn, if any, is over
                notes = None
            if agent and text.startswith("<fork-boilerplate>"):
                text = FORK.sub("", text, count=1).strip()
            if said := persons(text, (rec.get("origin") or {}).get("kind"), full):
                out.append(Entry("you", said, at))
        elif kind == "attachment" and (queued := rec.get("attachment") or {}).get("type") == QUEUED:
            if not agent and KEEP_ASKED.search(text := _text(queued.get("prompt"))):   # the ask, taken into a running turn
                notes = Notes(at)
                out.append(notes.entry)
            elif said := persons(text.strip(), queued.get("commandMode"), full):
                out.append(Entry("you", said, at))
        elif kind == "assistant":
            for part in msg.get("content") or []:
                if not isinstance(part, dict):
                    continue
                if notes is not None:   # the notes turn's own: counted, not shown
                    notes.take(part.get("text", "") if part.get("type") == "text" else "")
                elif part.get("type") == "text" and part.get("text", "").strip():
                    if out and out[-1].who == "claude":   # one reply split across records
                        out[-1].text += "\n\n" + part["text"].strip()
                    else:
                        out.append(Entry("claude", part["text"].strip(), at))
                elif part.get("type") == "tool_use" and part.get("name") == HANDBACK \
                        and isinstance(message := (part.get("input") or {}).get("message"), str) and message.strip():
                    out.append(Entry("claude", message.strip(), at))
                elif part.get("type") == "tool_use" and not WHEELHOUSE_TOOL.match(part.get("name", "")):
                    out.append(Entry("tool", tool_line(part.get("name", "?"), part.get("input")), at))
    return out if limit is None else out[-limit:]


def held(recs: list[dict], full=None) -> list[str]:
    """What the person said in prompts Claude Code holds for the session but hasn't taken up
    yet, oldest first: its queue as the transcript keeps it (queue-operation records: enqueue
    joins it, dequeue takes the first, remove and popAll take theirs). A prompt the session
    is seen to take, as a turn of its own or folded into one (QUEUED), leaves it then,
    whatever the queue's records say: they don't always balance. Each take is paired with one
    record of a prompt leaving, whichever is written first, so of two the same one stays held."""
    queue, left, taken = [], Counter(), Counter()   # left by a record, not seen taken; and the reverse
    for rec in recs:
        kind, attached = rec.get("type"), rec.get("attachment") or {}
        if kind == "user" or (kind == "attachment" and attached.get("type") == QUEUED):
            text = _text((rec.get("message") or {}).get("content") if kind == "user" else attached.get("prompt")).strip()
            if left[text]:
                left[text] -= 1
            elif text in queue:
                queue.remove(text)
                taken[text] += 1
        elif kind == "queue-operation":
            op, text = rec.get("operation"), _text(rec.get("content")).strip()
            if op == "enqueue":
                queue.append(text)
            elif op == "remove" and taken[text]:   # its take already seen
                taken[text] -= 1
            elif op == "popAll":
                queue, left, taken = [], Counter(), Counter()
            elif op in ("remove", "dequeue"):   # a dequeue is the first's still queued, never a take's seen
                gone = text if op == "remove" else queue[0] if queue else None
                if gone in queue:
                    queue.remove(gone)
                    left[gone] += 1
    return [said for text in queue if (said := persons(text, None, full))]


def waiting_in_tab(recs: list[dict]) -> str | None:
    """What the session is waiting on the person for in its own tab, if the transcript shows it."""
    answered, asked = set(), None
    for rec in recs:
        for part in (rec.get("message") or {}).get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_result":
                answered.add(part.get("tool_use_id"))
            elif part.get("type") == "tool_use" and part.get("name") in ASKS_IN_TAB:
                asked = part
    return ASKS_IN_TAB[asked["name"]] if asked and asked.get("id") not in answered else None


def hard_breaks(text: str) -> str:
    """The person's text as markdown that keeps their line breaks: markdown would join
    lines split by a single newline into one paragraph."""
    return re.sub(r"(?<!\n)\n(?!\n)", "  \n", text)


def boundary_tokens(meta: dict) -> tuple[int | None, int | None]:
    """A compact_boundary's sizes, before and after (its compactMetadata), in tokens."""
    meta = meta or {}
    pre = meta.get("preTokens", meta.get("pre_tokens"))
    post = meta.get("postTokens", meta.get("post_tokens"))
    return (pre if isinstance(pre, int) else None), (post if isinstance(post, int) else None)


TAIL_BYTES = 1 << 20   # how much of a transcript's end tail_sizes reads: a turn's records, and some


def tail_sizes(path: str | Path | None) -> dict:
    """A tab's sizes from the end of its transcript, for the plugin's compaction hooks (#244):
    "context", the last assistant turn's input (as the context bars count it), and "before" and
    "after" from the last compact_boundary. Empty when unreadable: a hook never fails for it."""
    out: dict = {}
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL_BYTES))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return out
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if "before" not in out and rec.get("type") == "system" and rec.get("subtype") == "compact_boundary":
            out["before"], out["after"] = boundary_tokens(rec.get("compactMetadata") or rec.get("compact_metadata"))
        if "context" not in out and rec.get("type") == "assistant" and (u := (rec.get("message") or {}).get("usage")):
            out["context"] = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens",
                                                       "cache_creation_input_tokens"))
        if "before" in out and "context" in out:
            break
    return out


def _hhmm(at: str) -> str:
    return f" · {at[11:16]}Z" if len(at) >= 16 else ""


def blocks(name: str, tab: str | None, recs: list[dict] | None, queued=(), full=None,
           sending=(), stages=(), older: bool = False, beyond: str | None = None,
           behind: str | None = None, passed=()) -> list[tuple[str, str]]:
    """The conversation as (who, markdown) blocks, then the person's general messages on
    their way: sent, but not yet taken up by the session, Claude Code holding them (held)
    or the wheelhouse not yet passing them on (sending); then those still queued for it.
    who is head, warn, note, tool, you or claude: the app colours
    the person's words apart from Claude's. tab None: the session runs in the wheelhouse,
    where its permission prompts and questions are items, so there's no tab to wait in.
    full: the person's message by id (entries). stages: a compaction's stage lines and its
    overlay's dock entry (#244, #324), as Entry("stage" or "dock", text, at), placed by time among the rest.
    older: recs are a session's last pages (read_back), with more before them, read once the
    view is scrolled to its top (OLDER, #347). Then a stage from before recs' first record is
    left out with the turns around it: a compaction's lines show with the span they're in.
    beyond: recs are as far back as it's read (MAX_OLDER), with more before them in this file
    (BEYOND), never read here. behind: the ref of a permission or question the session's turn
    waits on (#423): the messages on their way are queued behind it, not sending. passed: the
    person's general messages the wheelhouse passed on lately, as (text, when claimed): each
    sending still until the transcript shows it, held or said since, so a message sent stays
    in place and only its status changes (#429)."""
    where = (f"_Tab: **{tab}**. Permission prompts and slash commands need that tab._" if tab else
             "_Runs in the wheelhouse: its permission prompts and questions come to the inbox. "
             "Shell opens it in a terminal tab._")
    out = [("head", f"## {name} · conversation\n\n{where}")]
    if recs is None:
        out.append(("note", "_No transcript found for this session yet._"))
    elif tab and (waiting := waiting_in_tab(recs)):
        out.append(("warn", f"> ⚠ **Waiting for you in its tab:** {waiting}."))
    if older or beyond:
        out.append(("note", BEYOND.format(path=beyond) if beyond else OLDER))
        first = next((r["timestamp"] for r in recs or [] if r.get("timestamp")), None)
        if first:   # a stage with no time stays put
            stages = [e for e in stages if e.who == "dock" or not e.at or e.at[:26] >= first[:26]]
    said = entries(recs or [], full, limit=None)
    if stages:   # by time, a stage after anything said at the same moment; one with no time stays put
        merged, todo = [], sorted(stages, key=lambda e: e.at)
        for e in said:
            while e.at and todo and todo[0].at[:26] < e.at[:26]:
                merged.append(todo.pop(0))
            merged.append(e)
        said = merged + todo
    out += [entry_block(e) for e in said]
    on_way = held(recs or [], full)
    shown = Counter(on_way)   # one passed on as these were read is Claude Code's already: shown once, two the same twice
    for body, at in passed:   # a turn or a held line may carry several: each is in its text
        its = flat(body)
        if not any(its in flat(e.text) for e in said if e.who == "you" and (not e.at or e.at[:19] >= (at or "")[:19])) \
                and not any(its in flat(w) for w in shown):   # held: shown already
            on_way.append(body)
    for body in sending:
        if shown[body]:
            shown[body] -= 1
        else:
            on_way.append(body)
    way = f"queued behind {behind}" if behind else "sending"
    out += [("you", f"**you · {way}**\n\n{hard_breaks(body)}") for body in on_way]
    out += [("you", f"**you · queued**\n\n{hard_breaks(body)}") for body in queued]
    return out


def flat(text: str) -> str:
    """A message's text as it reads once delivered and read back (general_text): its line
    breaks as the monitor splits them (\r\n among them), its ends stripped."""
    return "\n".join(text.splitlines()).strip()


def entry_block(e: Entry, label: str | None = None) -> tuple[str, str]:
    """One entry as a (who, markdown) block, headed by who it is or by label."""
    if e.who == "tool":
        return "tool", "`⚙ " + e.text.replace("`", "'") + "`"
    if e.who == "note":
        return "note", f"_{e.text}{_hhmm(e.at)}_"
    if e.who in ("stage", "dock"):   # plain Text, never Markdown (#244): the app renders it as is
        return e.who, e.text
    if e.who == "crash":   # plain Text too: an error's own words (#381)
        return e.who, f"{e.text}{_hhmm(e.at)}"
    text = hard_breaks(e.text) if e.who == "you" else e.text
    return e.who, f"**{label or e.who}**{_hhmm(e.at)}\n\n{text}"


AGENT_HEAD = "### Its conversation"
NO_AGENT_LINK = ("_No subagent transcript is linked to this item: the session posted it itself, and the "
                 "wheelhouse hasn't matched it to one of the session's subagents._")
NO_AGENT_FILE = "_Its transcript isn't found beside its session's yet, so only what the session's transcript says of it shows._"


def prompt_entry(rec: dict | None) -> Entry | None:
    """A subagent's prompt, from its prompt_record: a skill's is what the skill was asked, or
    its name if it was asked nothing."""
    if rec is None:
        return None
    if rec.get("isMeta"):
        text = _text((rec.get("message") or {}).get("content"))
        cut = text.rfind(SKILL_ARGS)
        asked = text[cut + len(SKILL_ARGS):].strip() if cut >= 0 else ""
        if not asked and (base := SKILL_BASE.search(text)):   # asked nothing: the skill's name
            asked = PurePosixPath(base.group(1).strip()).name
        return Entry("you", asked, rec.get("timestamp", "")) if asked else None
    return next((e for e in entries([rec], agent=True) if e.who == "you"), None)


def agent_blocks(recs: list[dict] | None, linked: bool = True, prompt: dict | None = None) -> list[tuple[str, str]]:
    """A subagent's own conversation, from its transcript, as (who, markdown) blocks: the
    prompt its session gave it (prompt, its prompt_record, read apart from recs, the
    tail after it, so it shows however long the subagent runs), its tool calls and
    replies, and its result, the last of them. What the session sends it later
    (SendMessage) is the session's. None for recs: its transcript isn't found; linked
    False: the item isn't tied to a subagent at all."""
    out = [("head", AGENT_HEAD)]
    if not linked:
        return out + [("note", NO_AGENT_LINK)]
    if recs is None:
        return out + [("note", NO_AGENT_FILE)]
    first, said = prompt_entry(prompt), entries(recs, agent=True)
    if not (first or said):
        return out + [("note", "_Nothing in its transcript yet._")]
    return out + ([entry_block(first, "prompt")] if first else []) \
        + [entry_block(e, "session" if e.who == "you" else None) for e in said]


def agent_path(main: Path, sid: str, agent_id: str) -> Path:
    """Where Claude Code writes a subagent's own transcript, beside its session's (subagents.py)."""
    return main.parent / sid / "subagents" / f"agent-{agent_id}.jsonl"


def markdown(name: str, tab: str, recs: list[dict] | None, queued=()) -> str:
    return "\n\n".join(md for _, md in blocks(name, tab, recs, queued))


class Follower:
    """One session's transcript, re-read only when the file has changed: its last page at
    first (read_back), then only what's appended (read_on), and older pages as the view asks
    for them (older, #347). Grown past two pages with none asked for, its last page is read
    afresh, so a session followed for days holds what one just opened does."""
    sidechain = False   # a session's: its subagents' records are left out (tail_records)

    def __init__(self, sid: str, projects: Path | None = None):
        self.sid, self.projects = sid, projects
        self.path: Path | None = None
        self.seen = None
        self.recs: list[dict] | None = None
        self.blocks_key, self.blocks = None, None   # the app's rendering of recs, kept with them
        # the bytes recs were read from, [start, end), the file's inode and the bytes before
        # end (mark_at), its said records counted, and the pages read before the last (older),
        # nearest first: where what came after each starts, and how many records it put before
        self.start = self.end = self.inode = self.mark = None
        self.said = 0
        self.pages: list[tuple[int, int]] = []

    def find(self) -> Path | None:
        return locate(self.sid, self.projects)

    def read(self) -> list[dict] | None:
        if self.path is None:
            self.path = self.find()
            if self.path is None:
                return None
        try:
            st = self.path.stat()
        except OSError:   # gone: said so, not its last turns left standing
            self.forget()
            return None
        if (st.st_size, st.st_mtime_ns) != self.seen:
            self.seen = (st.st_size, st.st_mtime_ns)
            self.recs = self.load(self.path)
        return self.recs

    def load(self, path: Path) -> list[dict]:
        """What's appended since the last read, after what was read, while the file has only
        grown (the same inode, no shorter, the MARK bytes before where the last read ended
        the same) by less than SCAN; else its last page afresh."""
        st = path.stat()
        if self.recs is not None and self.end is not None and st.st_ino == self.inode \
                and self.end <= st.st_size < self.end + SCAN and (self.depth or self.said < 2 * PAGE) \
                and mark_at(path, self.end) == self.mark:
            new, self.end = read_on(path, self.end)
            self.said += sum(map(says, new))
            recs = self.recs + new
        else:
            recs, self.start, self.end = read_back(path)
            self.inode, self.pages, self.said = st.st_ino, [], sum(map(says, recs))
        self.mark = mark_at(path, self.end)
        return recs

    @property
    def depth(self) -> int:
        """The pages read before the last."""
        return len(self.pages)

    def view(self, depth: int) -> list[dict] | None:
        """recs as shown depth pages before the last, at most as many as are read (#347)."""
        if self.recs is None:
            return None
        return self.recs[sum(n for _, n in self.pages[min(depth, self.depth):]):]

    def more(self, depth: int | None = None) -> bool:
        """Whether there's more before what's shown depth pages back (all that's read, None):
        not at the transcript's start."""
        return self.recs is not None and (depth is not None and depth < self.depth or bool(self.start))

    def older(self) -> bool:
        """A page from before what's read, put before it (read_back, #347): read on till it shows
        something (entries), or the transcript's start. False with none."""
        if not self.more():
            return False
        start, recs = self.start, []
        while self.start:   # each page tested alone: what's gathered isn't parsed again
            page, self.start, _ = read_back(self.path, self.start)
            recs = page + recs
            if entries(page, limit=None):
                break
        self.pages.append((start, len(recs)))
        self.recs, self.said = recs + self.recs, self.said + sum(map(says, recs))
        return True

    def drop(self) -> None:
        """The pages read before the last let go: nobody shows them (#347). Grown past two
        pages, its last is read afresh again (load)."""
        if self.pages:
            self.recs, self.start = self.view(0), self.pages[0][0]
            self.pages, self.said = [], sum(map(says, self.recs))

    def forget(self) -> None:
        self.path = self.seen = self.recs = None
        self.blocks_key = self.blocks = None
        self.start = self.end = self.inode = self.mark = None
        self.said = 0
        self.pages = []


class AgentFollower(Follower):
    """One subagent's own transcript (agent_path), followed as a session's is: re-read only
    when it has changed, its tail only, and its prompt once from its start. main: its
    session's transcript, if already known."""
    sidechain = True

    def __init__(self, sid: str, agent_id: str, main: Path | None = None, projects: Path | None = None):
        super().__init__(sid, projects)
        self.agent_id, self.main = agent_id, main
        # its prompt (prompt_record, agent_blocks): read once, as the file only grows
        self.prompt: dict | None = None

    def load(self, path: Path) -> list[dict]:
        """The tail after its prompt: what comes before that isn't the subagent's."""
        if self.prompt is None:
            self.prompt = prompt_record(path)
            if self.prompt is None:
                return []
        recs, uuid = tail_records(path, sidechain=True), self.prompt.get("uuid")
        if prompt_entry(self.prompt) is None:   # no prompt in it at all (it starts mid-way): kept whole
            return recs
        at = next((i for i, r in enumerate(recs) if (r.get("uuid") == uuid if uuid else r == self.prompt)), None)
        return recs if at is None else recs[at + 1:]

    def forget(self) -> None:
        super().forget()
        self.prompt = None

    def find(self) -> Path | None:
        main = self.main or locate(self.sid, self.projects)
        path = main and agent_path(main, self.sid, self.agent_id)
        return path if path and path.exists() else None
