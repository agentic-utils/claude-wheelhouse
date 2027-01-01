"""The wheelhouse app: a Textual app. It reads and acts through a client (client.py): the
daemon's hub, over HTTP and SSE, or with --local a hub of its own, in process."""

import asyncio
import bisect
import collections
import contextlib
import dataclasses
import difflib
import functools
import itertools
import gc
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NamedTuple, Self

from rich.console import Group, RenderableType
from rich.markdown import Markdown as RichMarkdown
from rich.segment import Segment
from rich.style import Style
from rich.cells import cell_len
from rich.color import Color
from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding
from textual.cache import LRUCache
from textual.message import Message
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.drivers.linux_driver import LinuxDriver
from textual.errors import NoWidget
from textual.content import Content
from textual._context import visible_screen_stack
from textual.geometry import Offset, Region
from textual.renderables.background_screen import BackgroundScreen
from textual.screen import ModalScreen, Screen
from textual.scrollbar import ScrollBar
from textual.selection import SELECT_ALL, Selection
from textual.strip import Strip
from textual.suggester import SuggestFromList
from textual.widget import Widget
from textual.widgets.option_list import Option
from textual.widgets.text_area import Selection as Span
from textual.worker import get_current_worker
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    DirectoryTree,
    Footer,
    Input,
    Label,
    RadioButton,
    RadioSet,
    SelectionList,
    OptionList,
    Select,
    Static,
    TextArea,
)

from . import api, away, callout, compactor, quickshell, repaint, columns, docblocks, docroots, emoji, mdserve, features, helper, models, ordering, prs, search, steps, subagents, transcript, transcript_usage, tutorial, whatsnew
from .rows import KIND_COLOUR, KeepColours, RowTips, faded, marked, plain
from .callout import TourCallout
from .client import LOST, LocalClient, Unreachable
from .host import MCP_CONNECTOR, NUDGE_TOKENS, SHELL_OPENING
from .hub import COMPACT_RELAUNCH_WAIT, VERBS, Done, wake_verb, compacting_now, operating, lifeless, state as hub_state, Event, aimed, display_name, host_context, short
from .knurl import KnurlRender
from .splitter import SlotSplitter, Splitter, fit
from textual.css.scalar import Unit
from .tour import LIT as tour_lit, NOTES, PAUSED, ROWS as tour_rows, SHUN as tour_shun, TOPUP, TOUR, Tour, offered, opening
from .store import (CLOSABLE, DEFAULT_THEN, closable, FROM_COORDINATOR, is_coordinator, DELETED, DISMISSABLE, FINISHED_RANK, PARENTS, RUNNABLE, SETTLED, SETTLED_RANK, SessionGone, Store, db_path, default_runner,
                    family, inbox_rank, mcp_servers, mode, pinned, runner, spared, stamp, standing, OFFERS_RULE)
from .unsent import Unsent

repaint.install()   # a partial update renders and writes only what it changes (#385)

MATRIX = "#00ff41"
OFF = "#666666"   # a disabled button's dark grey, under black text (#107)
SHIMMER = ["#ff2a6d", "#ff7b00", "#ffd300", "#05d9e8", "#7b61ff", "#d300c5"]
DECISION = "bold #b967ff"   # an unseen decision: noticeable, not urgent
UNREAD = ("unseen", "new", "updated")   # a decision or doc the person hasn't looked at yet, in DECISION
STATUS_STYLE = {"live": "bold #00ff41", "stalled": "bold #ffd300", "starting": "#05d9e8",
                "dead": "bold #ff2a6d", "forgetting": "bold #d300c5", "parking": "bold #d300c5",
                "relaunching": "bold #05d9e8"}
BLINK_FRAMES = 7   # a busy session's dot: 0.7 s at its colour, then 0.7 s dimmed (dot_dimmed), at FRAMES a second
DIM = 0.4   # a busy session's dot, dimmed: this share of its colour (dimmed)
LARGE_CONTEXT = "bold #ff9f1c"   # a live session's dot at or past the Compact question's size (NUDGE_TOKENS)
QUIET_AGENT = "bold #ffb000"   # a running subagent the watchdog flagged quiet (#328, watchdog.py): its status, amber
TITLE = " ▓▒░ CLAUDE·WHEELHOUSE ░▒▓ "
FRAMES = 10   # frames a second that the shimmer, the eyes and the bars are counted in, whatever the rate drawn
SHIMMER_PERIOD = 2 * len(SHIMMER)   # the title's frames before its colours come round again (shimmer)
UNREACHABLE = Text(" daemon unreachable: reconnecting… ", style="bold #000000 on #ff2a6d")   # the title, while it is
# seconds the person must stay on an item, without a break, before it counts as looked at:
# an unseen decision becomes seen, the tour sees a question opened (dwelt). Passing over it does neither
DWELL = 1.0
# seconds with no key before a text box's cursor blinks again (hold_cursor). A terminal sends
# no key release: a held key repeats after an initial delay of about half a second, then
# every few tens of ms, so a gap longer than both means every key has been let go
QUIET = 0.6
NOTHING_SELECTED = "Select an item, or a session to follow its conversation."
UNDO_LANDING = "{key}: the undo is still putting rows back, try again in a moment"   # Delete asked mid-undo (#235)
# the person's words in terminal green, Claude's in white as in the Claude app
VOICE = {"you": MATRIX, "claude": "#e8e8e8", "pr": "#e8e8e8", "head": "#05d9e8",
         "warn": "bold #ffd300", "note": "#777777", "tool": "#777777", "doc": "#e8e8e8",
         "stage": "#2f8cff", "crew": "#9cc8ff", "dock": "#2f8cff",   # a compaction's stage lines (#244) in its eye's blue, the overlay's crew (#324) lighter
         "crash": "bold #ff4b3e"}   # a host's crash (#381) in the red alert's red
# the big compactor's roles (compactor.ROLES, #287): the walls and crew in the compaction blue,
# sparks and the hatch light in amber, the dianoga in green, a red alert (Star Trek) in red,
# a neuralyzer's flash (Men in Black) in white
ART_STYLE = {"wall": "#2f8cff", "seam": "#1f5daa", "crew": "bold #9cc8ff", "sludge": "#1f5daa",
             "spark": "bold #ffb000", "hatch": "bold #ffb000", "dianoga": "bold #6fcf3f",
             "alert": "bold #ff4b3e", "flash": "bold #ffffff", "text": "#2f8cff"}
DOCK_FPS = 4   # the compaction overlay's frames a second (#287, #327), no more than the app's own rate (features.animation_fps)
EYES_FPS = 5   # the most frames a second the title's shimmer and the eyes are drawn at, whatever ANIMATION_FPS asks (#327)
# the animation yields (#385): it rests REST seconds after a key, click or pointer move, and a
# frame due more than LATE seconds late (the loop or the core busy) draws it at SLOW_FPS until
# its frames have come on time for SLOW_HOLD seconds
REST = 1.0
LATE = 0.020
SLOW_FPS = 1
SLOW_HOLD = 2.0
# the refresh tick waits for input (#401): it skips refresh_data within TICK_WAIT seconds of a key
# or click, and refreshes once that long has passed without one, or once TICK_HOLD has passed since
# its last refresh, so typing on never leaves the inbox stale for long. A module pane's hook (each_pane)
# that takes over PANE_SLOW seconds is logged to app.log beside the database, at most once a
# PANE_SLOW_EVERY seconds for each pane and hook
TICK_WAIT = 0.3
TICK_HOLD = 2.0
# the permission dialog (#423) opens only once this long has passed without a key or click, and
# never while a focused text box holds unsent text: a pause mid-sentence never puts it in the way
PROMPT_QUIET = 2.0
PANE_SLOW = 0.020
PANE_SLOW_EVERY = 60.0
LAG_EVERY = 300   # ticks (about seconds) between app.log's lines on the loop's lag (LoopLag, #405)


class LoopLag:
    """How late the event loop runs the app's 1 s tick (#405), a line in app.log beside the
    database every LAG_EVERY ticks: the lag's p95 and max. Lag is a gap between fires past the
    period, as frame_due reads it; a beat Textual dropped counts as a period late. No timer of
    its own: what holds up input holds up the tick too."""

    def __init__(self, path: Path, period: float = 1.0) -> None:
        self.path, self.period = path, period
        self.before: float | None = None
        self.lags: list[float] = []

    def fired(self, at: float) -> None:
        if self.before is not None:
            self.lags.append(max(0.0, at - self.before - self.period))
        self.before = at
        if len(self.lags) >= LAG_EVERY:
            self.write()

    def write(self) -> None:
        lags, self.lags = sorted(self.lags), []
        if not lags:
            return
        p95 = lags[min(len(lags) - 1, int(len(lags) * 0.95))]
        # as pane_timed's lines (#401): stamped, then what
        line = (f"{away.stamp(away.now())} loop lag: p95 {p95 * 1000:.0f} ms, max {lags[-1] * 1000:.0f} ms "
                f"over {len(lags)} ticks\n")
        with contextlib.suppress(OSError):   # a log line is never worth failing the app for
            with open(self.path, "a") as log:
                log.write(line)
# a doc block (doc_blocks) longer than this is rendered on a thread (Transcript._layout): a
# 42 KB one takes Rich a second or two, which the loop would otherwise stall for
RENDER_OFF_LOOP = 2000
TOUR_OFFER_KEPT = 10   # seconds tour_offer's answer is kept while nothing it reads has moved
DETAIL_SETTLE = 0.06   # seconds a selection rests before a conversation not yet rendered renders (show_detail)
DETAIL_INLINE = 8   # ... and the most blocks not rendered yet that render on the loop at once
OLDER_SETTLE = 0.3   # seconds a conversation rests at its top before a page more of it is read (reached_top, #347)
LANE_TURN = 0.5   # seconds between a waiting call's looks at whether the app is closing (wait_turn)
LANE_POLL = 0.005   # seconds between looks at the command lane, while a key waits for it to land (land)
CALLS_WAIT = 10   # seconds the app's close waits, in all, for the calls under way: a Delete's, a Ctrl+Z's, the lane's (send_off)
RENDERING = ("note", "_rendering…_")
CONVERSATION_RETRY = 2   # seconds before a conversation fetch that brought nothing (unreachable, busy) is tried again
READING = "_reading…_"   # a conversation while it's fetched off the loop (WheelhouseApp.conversation)
BROWSER_READ_WAIT = 10.0   # seconds the doc server waits for a doc read for the browser (#436)
READING_DIALOG = "reading…"   # a dialog's place while what it shows is read (Reading, #391)


def completed(item, busy=frozenset()) -> bool:
    """What the inbox counts as completed (#235): an item Delete can clear (closable) that is done
    with, settled or finished (store.standing: a task done or dropped, a subagent done or failed,
    a PR merged or closed, a question answered or closed, a decision seen, a doc read), with no word
    of the person's queued or awaiting a reply on it (busy). Never one pinned. The rows Ctrl+A
    marks, Ctrl+Delete deletes, and autocleanse hides."""
    return closable(item) and not pinned(item) and standing(item, busy) != "active"


def under_way_parents(items, busy=frozenset()) -> set[str]:
    """The row keys of every item among `items` with a child, at any depth, not completed: kept
    in sight by autocleanse, and by Ctrl+Delete, so the child never shows without its parent (#235)."""
    by_key = {item_key(it): it for it in items}
    held: set[str] = set()
    for it in items:
        if completed(it, busy):
            continue
        seen, ref = set(), parent_of(it)
        while ref and (key := f"{it['session_id']}|{ref}") in by_key and key not in seen:
            seen.add(key)
            held.add(key)
            ref = parent_of(by_key[key])
    return held


def slot(name: str) -> "Slot":
    """One of the seven places a pane goes (api.SLOTS, .plan/modules.md), found by its name.
    Its splitters size it, not the pane in it. Empty, it collapses (WheelhouseApp.collapse)."""
    return Slot(name=name, id="slot-" + name.replace(".", "-"), classes="slot")


# the core's panes (.plan/modules.md): each one's id, as layout.slots and the tour
# (callout.PANES) name it, then its widget's id and its default slot. A module's pane is
# named by its module's id, which is its widget's id too
CORE_PANES = {"sessions": ("sessions-pane", "left.top"), "session-info": ("session-info-pane", "left.bottom"),
              "items": ("items-pane", "middle.top"), "detail": ("detail-pane", "right")}
PANE_OF = {widget: pane for pane, (widget, _) in CORE_PANES.items()}
# the least room a pane needs, (columns, rows): its slot and column grow to it wherever it
# goes (WheelhouseApp.fit_panes), every core pane its own. Every button its caption and a row
# of description; the session list's header and three sessions (#58: the stats give way
# first, columns.py sharing only what the minimums leave); the inbox's header; the detail
# pane's text beside its scrollbar. Small enough that any one column of them, as arranged by
# default, fits 80 by 24 (the left: Session info's 12, Sessions' 6, the stats' row and two
# splitters in 21 rows)
PANE_MINIMUM = {"session-info": (39, 12), "sessions": (12, 6), "items": (12, 3), "detail": (24, 3)}


def pane_of(widget: Widget) -> str:
    """The pane a widget in a slot is: a core pane's id, a module's (a card's: the module it's for)."""
    return getattr(widget, "pane_id", None) or PANE_OF.get(widget.id, widget.id or "")


def minimum(widget: Widget) -> tuple[int, int]:
    """The least room a pane needs, (columns, rows): a core pane's PANE_MINIMUM, a module
    pane's own (its widget's PANE_MINIMUM, api), else none."""
    return PANE_MINIMUM.get(pane_of(widget)) or getattr(widget, "PANE_MINIMUM", (0, 0))


def arrange(saved: dict[str, str], defaults: dict[str, str]) -> dict[str, str]:
    """Where each pane goes (.plan/modules.md, "Swapping panes"), as {pane: slot}, from each
    pane's default slot (`defaults`, in the order they take an empty one) and the layout kept
    (layout.slots, {slot: pane}). A pane kept goes where it was; a slot kept for a pane
    that isn't there (a module uninstalled or disabled) stays empty, so it collapses and the
    pane's return finds it. Any other pane goes to its default slot if that's empty, else
    the first empty one, a slot kept for an absent pane only once none is free, and with
    none at all to its default slot, beside what's there."""
    out: dict[str, str] = {}
    for place, pane in saved.items():
        if place in api.SLOTS and pane in defaults and pane not in out and place not in out.values():
            out[pane] = place
    held = {place for place, pane in saved.items() if place in api.SLOTS and pane not in defaults}
    for pane, home in defaults.items():   # first, those whose default slot is free
        if pane not in out and home not in out.values() and home not in held:
            out[pane] = home
    for pane, home in defaults.items():
        if pane not in out:
            empty = [s for s in api.SLOTS if s not in out.values()]
            room = [s for s in empty if s not in held] or empty
            out[pane] = room[0] if room else home
    return out


def least(place: Widget) -> int:
    """The fewest rows a slot keeps while its column has room: the stylesheet's min-height or
    its panes' (PANE_MINIMUM, as fit_panes sets it), whichever is more. Not its min-height as it
    stands, which lay_columns lowers in a column too short for them (#132)."""
    scalar = place.styles.base.min_height
    own = int(scalar.value) if scalar is not None and scalar.unit == Unit.CELLS else 1
    return max([own] + [minimum(w)[1] for w in place.children])


def compact_rows(place: Widget) -> int:
    """A compact slot's rows: its panes' least (fit_compact sets them)."""
    height = place.styles.height
    return int(height.value) if height is not None and height.unit == Unit.CELLS else place.outer_size.height


def cells(scalar) -> float:
    """A stylesheet's minimum as cells: none, 0."""
    return scalar.value if scalar is not None else 0


def kept_slots(value: str | None) -> dict[str, str]:
    """layout.slots as kept, {slot: pane}; anything else, an empty one."""
    try:
        kept = json.loads(value or "{}")
    except ValueError:
        return {}
    return {k: v for k, v in kept.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(kept, dict) else {}


def rehome(widget: Widget, to: Widget) -> None:
    """A pane moved to another slot, the same widget with its state (its rows, scroll, timers,
    workers): Textual mounts a widget once, so remove and mount would need a new one, and
    move_child stays within a parent. Done as move_child does it, across parents, through
    Textual's internals (_nodes, _attach): pyproject.toml pins textual below 8.3 for this,
    so check it before widening the pin."""
    old = widget.parent
    old._nodes._remove(widget)
    widget._attach(to)
    to._nodes._append(widget)
    widget.app.update_styles(widget)
    old.refresh(layout=True)
    to.refresh(layout=True)


class ClickOpened(NamedTuple):
    """What a click on a doc did as it opened its editor, undone if the click turns out to be a
    double-click's first (WheelhouseApp.undo_click, #253): when and where on the screen, the
    doc item's quote it replaced and the tab its panes showed."""
    editor: "DocEditor"
    when: float
    at: Offset
    target: tuple[str, str] | None
    quote: str | None
    panes: "DocPanes | None"
    tab: str | None


# where a double-click opens what Detail shows full screen, or goes back from it (full_screen_click, #253)
FULL_SCREEN_AREAS = {"detail-scroll", "detail-thread-scroll", "thread-scroll", "docview-scroll", "docview-thread-scroll"}
LAYOUT = "layout."   # settings: each splitter's size, by its key, as a share of its parent
# a doc item in Detail and full screen (.plan/docs-section.md): split, the doc over its thread
# (their splitter kept as layout.doc-thread), or tabbed (Doc, Thread, and Editor while it's
# open), switched by Ctrl+L and kept as layout.doc-view
DOC_THREAD, DOC_LAYOUT = "doc-thread", LAYOUT + "doc-view"
SPLIT, TABBED = "split", "tabbed"
DOC_TAB, THREAD_TAB, EDITOR_TAB = "doc", "thread", "editor"
QUOTE_CUT = 80   # a comment's quote of the block it's about: its first line, cut to this
SLOTS_KEY = LAYOUT + "slots"   # where each pane is, {slot: pane}, kept per TUI (.plan/modules.md)
SESSION_LABELS = ("", "session", "ctx", "?", "D", "✉")   # the session list's headers, as ordering.SESSION_COLUMNS
# keys no splitter has now, deleted at start: items sized the items over the stats,
# detail-pane the column between them and Detail, and session-info the description inside
# the sessions pane, before the six slots (.plan/modules.md); left-bottom sizes its slot now
RETIRED_LAYOUT = ("items", "detail-pane", "session-info")
DETAIL_ROOM = 40   # the columns Detail keeps on a narrow terminal while the others can give way


def eye_at(frame: int, width: int = 8) -> int:
    """Where the eye is at `frame`: all that changes from one of its frames to the next (cylon)."""
    return round((math.sin(frame / 4) + 1) / 2 * (width - 1))


def eye_change(was: int, now: int, width: int = 8) -> tuple[int, int] | None:
    """The eye's cells, first and past the last, that look different with its head at `now`
    rather than `was` (cylon): None if none do."""
    looks = [i for i in range(width) if min(abs(i - was), 3) != min(abs(i - now), 3)]
    return (looks[0], looks[-1] + 1) if looks else None


def dot_dimmed(frame: int) -> bool:
    """Whether a busy session's dot is dimmed at `frame`: BLINK_FRAMES on, then as many dimmed."""
    return frame // BLINK_FRAMES % 2 == 1


def dimmed(style: Style) -> Style:
    """`style` with its colour dimmed: the same hue, darker, for a busy session's dot (dot_dimmed)."""
    r, g, b = style.color.get_truecolor()
    return style + Style(color=Color.from_rgb(r * DIM, g * DIM, b * DIM))


EYE_RED = ("#ff0000", "#aa0000", "#550000")   # a busy session's eye: its head, then its tail
EYE_BLUE = ("#2f8cff", "#1f5daa", "#102e55")   # a compacting one's (#150)


def cylon(frame: int, width: int = 8, colours: tuple = EYE_RED) -> Text:
    """An eye sweeping back and forth with a fading tail: red, or blue while compacting."""
    pos = eye_at(frame, width)
    t = Text()
    for i in range(width):
        d = abs(i - pos)
        t.append("█" if d == 0 else "▓" if d == 1 else "░" if d == 2 else " ", style=colours[min(d, 2)])
    return t


def shimmer_phase(frame: int) -> int:
    """The title's look at `frame`: it comes round every SHIMMER_PERIOD frames (shimmer)."""
    return frame % SHIMMER_PERIOD


def shimmer(frame: int) -> Text:
    """The title at `frame`, one of SHIMMER_PERIOD looks, each built once."""
    return _shimmer(shimmer_phase(frame))


@functools.cache
def _shimmer(frame: int) -> Text:
    t = Text()
    for i, ch in enumerate(TITLE):
        t.append(ch, style=f"bold {SHIMMER[(i + frame) // 2 % len(SHIMMER)]}")
    return t


def system_clipboard() -> str | None:
    """The system clipboard's text, for a right-click paste. No terminal lets an app read
    it, so under WSL it's Windows', through PowerShell (on macOS, pbpaste) (most of a second: call it off the
    UI thread). None where there's no way to read it."""
    exe = shutil.which("powershell.exe")
    argv = [exe, "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"] if exe else ["pbpaste"]   # macOS
    try:
        out = subprocess.run(argv, capture_output=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.decode("utf-8", "replace").replace("\r\n", "\n").removesuffix("\n")   # PowerShell's own newline


def session_action(method):
    """Every action on a session goes through here. A session can end itself (or be ended
    from elsewhere) at any moment, including while one of our dialogs is open: then say
    so and repaint, rather than crash."""
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except (SessionGone, sqlite3.IntegrityError):
            self.notify("session no longer exists", severity="warning")
            if self.selected and self.client.session(self.selected[0]) is None:
                self.selected = None
            self.refresh_data()
        except Unreachable as e:   # the daemon: nothing was sent, and what's typed stays
            self.notify(str(e), severity="error")
    return guarded


CHILD = "child"   # item_rows: a row nested under its parent item
# the item list's pin column (store.pinned): two cells wide, as Rich and the terminal both count it
PIN, UNPINNED = "📌", "·"
GROUPED = ("agent", "doc")   # the kinds that sit in their session's group when no parent of theirs shows
TOGGLE = Style(color="#e8e8e8", bgcolor="#555555")   # a parent row's + / - at its right-hand end


def parent_of(item) -> str | None:
    """An item's parent's ref (items.parent_ref), None if it has none, or if it came from a
    daemon on older code, whose items have no such column."""
    try:
        return item["parent_ref"]
    except (KeyError, IndexError):
        return None


def item_rows(bands, names, collapsed=frozenset()) -> tuple[list[tuple], dict[str, int]]:
    """Each band's rows (active, settled, finished, as shown), as (item, place, band): place
    None for an inbox row, CHILD for one nested under its parent (items.parent_ref) straight
    after it, or its position in its session's group. A child goes with its parent, in its
    parent's band, while that parent shows; else it sits in its session's group, at the foot
    of its own band, as agents always have. A parent in collapsed shows none of its children.
    Also each shown parent's count of shown children."""
    shown = {item_key(it): it for b in bands for it in b}
    children: dict[str, list] = {}
    for b in bands:
        for it in b:
            parent = (ref := parent_of(it)) and shown.get(f"{it['session_id']}|{ref}")
            if parent is not None and parent["kind"] in PARENTS and parent is not it:
                children.setdefault(item_key(parent), []).append(it)
    nested = {id(c) for cs in children.values() for c in cs}
    rows = []
    for n, b in enumerate(bands):
        for it in b:
            if id(it) not in nested and it["kind"] not in GROUPED:
                rows.append((it, None, n))
                if item_key(it) not in collapsed:
                    rows += [(c, CHILD, n) for c in children.get(item_key(it), ())]
        # sorted is stable, so each group keeps inbox order
        grouped = sorted((it for it in b if id(it) not in nested and it["kind"] in GROUPED),
                         key=lambda it: (names.get(it["session_id"], ""), it["session_id"]))
        last, k = None, 0
        for it in grouped:
            k = k + 1 if it["session_id"] == last else 0
            last = it["session_id"]
            rows.append((it, k, n))
    return rows, {key: len(cs) for key, cs in children.items()}


def ref_text(item, child: bool = False, dim: bool = False) -> Text | str:
    """An inbox row's ref, in its kind's colour (KIND_COLOUR), dimmed under a child's └ or on a
    settled row; a kind with no colour (one newer code knows) as before."""
    label = f"└ {item['ref']}" if child else item["ref"]
    colour = KIND_COLOUR.get(item["kind"])
    if colour is None:
        return Text(label, style="dim") if child else label
    return Text(label, style=" ".join(s for s in ("dim" if child or dim else "", colour) if s))


def titled(item, style: str = "") -> Text | str:
    """An inbox row's title: a PR's with its repo's short name before it, dimmed; plain
    text, as ever, for any other with no style."""
    repo = prs.repo_of(ordering.field(item, "body")) if item["kind"] == "pr" and "#" not in item["ref"] else ""
    if not repo:
        return Text(item["title"], style=style) if style else item["title"]
    return Text.assemble(*([(f"{repo} · ", "dim")] if repo else []), (item["title"], style))


def item_tip(item, branches: dict[str, str] | None = None) -> str:
    """An inbox row's hover text: its ref and full title, a PR's with its repo, and on a line
    of its own its branches as the PRs pane has them ("<target> <= <source>", #424), if it does."""
    repo = prs.repo_of(ordering.field(item, "body")) if item["kind"] == "pr" and "#" not in item["ref"] else ""
    line = (branches or {}).get(ordering.field(item, "body")) if item["kind"] == "pr" else None
    return f"{item['ref']}  {repo + ' · ' if repo else ''}{item['title']}" + (f"\n{line}" if line else "")


def still_open(item) -> bool:
    """Whether a child is still under way: a question unanswered, a task or subagent not settled."""
    return (item["kind"], item["status"]) in {("question", "open"), ("permission", "open")} or (
        item["kind"] in ("task", "agent") and item["status"] not in SETTLED[item["kind"]])


def open_pr(item) -> bool:
    """Whether a PR item is still open on GitHub (a draft or open): Delete asks first."""
    return item["kind"] == "pr" and item["status"] in ("draft", "open") and not prs.is_mr(ordering.field(item, "body"))


def open_mr(item) -> bool:
    """Whether a PR item is a merge request still open on GitLab: Delete asks first."""
    return item["kind"] == "pr" and item["status"] in ("draft", "open") and prs.is_mr(ordering.field(item, "body"))


def open_question(item) -> bool:
    """Whether Delete on an item asks first for its own sake: a question the person has still to answer."""
    return item["kind"] == "question" and item["status"] == "open"


def open_questions_said(refs: list) -> str:
    """The open questions among the rows a Delete takes, said in its one dialog."""
    if not refs:
        return ""
    return (f" {refs[0]} is an open question." if len(refs) == 1 else
            f" {len(refs)} are open questions: {', '.join(refs)}.") + " Ctrl+Z undoes it."


def deleted_hint(show_finished: bool, undoable: bool = True) -> str:
    """What a delete's notice adds: where the finished go, and how to take it back."""
    said = ([] if show_finished else ["Alt+V shows finished items"]) + (["Ctrl+Z undoes it"] if undoable else [])
    return ": " + ", ".join(said) if said else ""


def unread(item) -> bool:
    """Whether a child is something the person hasn't looked at yet: a decision unseen, a doc new or updated."""
    return (item["kind"], item["status"]) in {("decision", "unseen"), ("doc", "new"), ("doc", "updated")}


def family_prompt(parents: list, family: list, marked: int = 1, pin: bool = False) -> str:
    """Delete on parents (one highlighted, or among `marked` rows): what they take with them,
    and how much of that is open or unread, and how many running children stay (spared)."""
    gone, kept = [it for it in family if not spared(it)], sum(map(spared, family))
    n, under_way = len(gone), [it for it in gone if standing(it) != "finished"]
    said = [f"{k} {what}" for k, what in ((sum(map(still_open, under_way)), "still open"),
                                          (sum(map(open_pr, under_way)), "still open on GitHub"),
                                          (sum(map(open_mr, under_way)), "still open on GitLab"),
                                          (sum(map(unread, under_way)), "unread")) if k]
    kids = f"{n} {'child' if n == 1 else 'children'}"
    if marked == 1:
        item = parents[0]
        ask = f"Delete {'pinned ' if pin else ''}{item['ref']} ({item['title']})" + (f" and its {kids}?" if n else "?")
    else:
        ask = f"Delete the {marked} marked rows" + (f" and the {kids} of {', '.join(it['ref'] for it in parents)}?"
                                                    if n else "?")
    return (ask + (f" {' and '.join(said)}." if said else "")
            + (f" {'It stays' if n == 1 else 'They stay'} deleted, even once finished or changed." if n else "")
            + (f" {kept} running {'child stays' if kept == 1 else 'children stay'} in the list, at the top level."
               if kept else ""))


def pinned_prompt(item, awaiting: bool, family: list = ()) -> str:
    """Delete on a pinned item: what it asks first, in one dialog with what its children
    (family) would ask. Yes clears its pin too."""
    head = family_prompt([item], family, pin=True) if family else f"Delete pinned {item['ref']}?"
    return (head + (" The file stays on disk." if item["kind"] == "doc" else "")
            + (" Your comment on it is still awaiting a reply." if awaiting else ""))


def item_key(item) -> str:
    """An item's row key in the item list."""
    return f"{item['session_id']}|{item['ref']}"


def band(rank: tuple) -> int:
    """Where an inbox rank (store.inbox_rank) puts an item: 0 active, 1 settled, 2 finished."""
    return 2 if rank[0] >= FINISHED_RANK else 1 if rank[0] >= SETTLED_RANK else 0


def hidden(widget: Widget) -> Widget:
    """A widget composed hidden (display none), shown when wanted."""
    widget.display = False
    return widget


def share(stored: str | None) -> float | None:
    """A kept splitter size, a share of its parent: None if it's missing, unreadable or not
    finite, else within 0 to 1 (splitter.fit takes it from there)."""
    try:
        value = float(stored)
    except (TypeError, ValueError):
        return None
    return min(max(value, 0.0), 1.0) if math.isfinite(value) else None


def pr_body(item) -> str:
    """A PR item's detail: its repo and URL; its live state is the PRs pane's. Shown as pr_text."""
    owner, repo, n = prs.parse(item["body"]) or ("", "", 0)
    if repo and prs.is_mr(item["body"]):
        return f"Merge request **{owner}/{repo}!{n}**: [{item['body']}]({item['body']})"
    return f"Pull request **{owner}/{repo}#{n}**: [{item['body']}]({item['body']})" if repo else item["body"]


def fence(text: str, info: str = "") -> str:
    """text in a Markdown code block, its fence longer than any run of backticks in it."""
    ticks = "`" * max(3, max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)
    return f"{ticks}{info}\n{text}\n{ticks}"


def command_body(item) -> str:
    """A command item's detail (#257): the command in a code block, exactly as it runs; its
    why is the item's title. Run, under it, opens it (RunButtons)."""
    return fence(item["body"], "bash")


def thread_blocks(found, session_name: str = "") -> list[tuple[str, str]]:
    """An item's detail and conversation, oldest first, as (who, markdown) blocks, from the
    item and its messages (client.thread): the person's messages (queued ones marked, and
    sent ones until the session has them), the session's replies, and its progress notes as
    quieter quotes."""
    if found is None:
        return [("note", "_gone_")]
    item, msgs = found
    ref = item["ref"]
    queued = any(m["draft"] for m in msgs)
    where = f"{session_name} · " if session_name else ""
    out = [("head", f"## {ref} · {item['title']}\n\n{where}`{item['kind']}` · **{item['status']}**"
                    f"{' · answer queued' if queued else ''} · updated {item['updated_at']}"),
           ("pr", pr_body(item)) if item["kind"] == "pr" else
           ("claude", command_body(item)) if item["kind"] == "command" else ("claude", item["body"] or "_no detail_")]
    for m in msgs:
        if m["author"] == "person" and "kind" in m.keys() and m["kind"] == "run":   # a run whose output wasn't sent: never the session's (#257)
            head, _, tail = m["body"].partition("\n\n")   # a failed run's captured tail, as it showed (#335)
            fence = "`" * max(3, max((len(r) for r in re.findall(r"`+", tail)), default=0) + 1)
            out.append(("note", f"_{head}_" + (f"\n\n{fence}\n{tail}\n{fence}" if tail else "")))
        elif m["author"] == "person":   # the coordinator's for the person said so (#413)
            who = "coordinator for you" if "kind" in m.keys() and m["kind"] == FROM_COORDINATOR else "you"
            out.append(("you", f"**{who}{' · queued' if m['draft'] else ' · sending' if not m['delivered_at'] else ''}** · "
                               f"{m['created_at']}\n\n"
                               f"{transcript.hard_breaks(m['body'])}"))
        elif m["kind"] == "reply":
            out.append(("claude", f"**claude** · {m['created_at']}\n\n{m['body']}"))
        else:   # a progress note (rows from before replies existed read as notes)
            out.append(("note", "\n".join([f"> _note · {m['created_at']}_", ">"]
                                          + [f"> {line}" for line in m["body"].splitlines()])))
    return out


def thread_markdown(store: Store, sid: str, ref: str, session_name: str = "") -> str:
    item = store.item(sid, ref)
    found = None if item is None else (item, store.thread(sid, ref))
    return "\n\n".join(md for _, md in thread_blocks(found, session_name))


@functools.lru_cache(maxsize=2048)
def _block_lines(who: str, md: str, width: int, console) -> list:
    """A block's rendered segments at one width: rendered once, though Textual measures a
    widget's height and then draws it, and a new turn leaves every older block as it was."""
    r = Text(md.strip("`"), style=VOICE[who]) if who == "tool" else pr_text(md) if who == "pr" \
        else Text(md, style=VOICE[who]) if who in ("stage", "crash") else RichMarkdown(md, style=VOICE[who])
    return list(console.render(r, console.options.update_width(width)))


def art_text(rows: tuple[str, ...], roles: tuple[str, ...]) -> Text:
    """A big compactor frame (Scene.frame) as Text, each run of cells in its role's colour."""
    out = Text(no_wrap=True, overflow="ellipsis")
    for i, (row, role) in enumerate(zip(rows, roles)):
        if i:
            out.append("\n")
        start = 0
        for j in range(1, len(row) + 1):
            if j == len(row) or role[j] != role[start]:
                out.append(row[start:j], style=ART_STYLE[compactor.ROLES[role[start]]])
                start = j
    return out


def pr_text(md: str) -> Text | RichMarkdown:
    """A PR item's detail (pr_body) as Detail shows it: its link without https://github.com/,
    any line of it opening the whole URL (prs.link, #139), not left to the terminal's own
    link detection, which opened the line clicked."""
    if prs.parse(md) is None:
        return RichMarkdown(md, style=VOICE["pr"])
    return Text("Pull request: ", style=VOICE["pr"]).append_text(prs.link(prs.canonical(md)))


class Blocks:
    """A conversation as one renderable for one widget. A Markdown widget makes a child per
    paragraph, and a long conversation's thousand children made every layout pass (each
    keypress, each refresh) take a quarter of a second."""

    def __init__(self, blocks: list[tuple[str, str]]):
        self.blocks = blocks

    def __rich_console__(self, console, options):
        for who, md in self.blocks:
            yield from _block_lines(who, md, options.max_width, console)
            yield Segment.line()


def render(blocks: list[tuple[str, str]]) -> Blocks:
    return Blocks(blocks)


def row_values(row) -> tuple:
    """A row's values as they are now, to compare with a later read: a row from the store or a
    daemon's dict alike, and one changed in place counts as changed."""
    return tuple(row.values()) if isinstance(row, dict) else tuple(row)


def same_rows(rows, kept: list[tuple] | None) -> bool:
    """Whether rows hold the values kept (row_values), compared one by one: nothing is kept
    for a read that matches, so a quiet second leaves no garbage behind it."""
    return kept is not None and len(rows) == len(kept) and all(row_values(r) == k for r, k in zip(rows, kept))


def same(a, b) -> bool:
    """Whether a cell is unchanged. Rich's Text equality ignores the base style, so a cell
    that only changed colour (a context bar crossing a grade, a row marked) counts too."""
    return a is b or a == b and getattr(a, "style", None) == getattr(b, "style", None)


def cell_width(cell) -> int:
    """A table cell's width: Text or a plain string."""
    return cell.cell_len if isinstance(cell, Text) else cell_len(str(cell))


def cut(name: Text, room: int) -> Text:
    """A name cut to `room` cells with an ellipsis, as it is if it fits: its text cut, never
    the ⟳ after it, which says the session needs relaunching."""
    if name.cell_len <= room:
        return name
    mark = 2 if name.plain.endswith(" ⟳") else 0
    head, tail = name[:len(name) - mark], name[len(name) - mark:]
    head.truncate(max(room - mark, 1), overflow="ellipsis")
    return Text.assemble(head, tail) if mark else head


def fill(table: DataTable, rows: list[tuple[str, tuple]], rebuild: bool = False) -> bool:
    """Show rows, (key, cells), in a table. With the same keys in the same order only the
    changed cells are updated, so the cursor stays put, unless it's to `rebuild`: a column's
    new width shows only in a rebuilt table. Otherwise the table is rebuilt
    without posting RowHighlighted: clear() puts the cursor on row 0 and the first new row
    highlights it, which made every refresh look like the person picking row 0 and back.
    Returns whether it rebuilt; the caller then puts the cursor back. A str cell shows as
    itself, never as markup (plain): a session's text reaches these tables. A row given the
    very cells it was given last (the caller's kept tuple, as paint_items' item_cells keeps
    them) is left as it is, uncompared: at 4,000 rows the compare was most of an arrow's
    cost (#327)."""
    filled = getattr(table, "filled", None)
    if not rebuild and filled is not None and [r.key.value for r in table.ordered_rows] == [k for k, _ in rows]:
        columns = list(table.columns)
        for key, raw in rows:
            if filled.get(key) is raw:
                continue
            filled[key] = raw
            for col, new, old in zip(columns, (plain(c) for c in raw), table.get_row(key)):
                if not same(new, old):
                    table.update_cell(key, col, new)
        return False
    with table.prevent(DataTable.RowHighlighted):
        table.clear()
        for key, raw in rows:
            table.add_row(*(plain(c) for c in raw), key=key)
    table.filled = dict(rows)
    return True


class Kept:
    """A function's answers, the newest `size` kept (functools.lru_cache), and asked without
    calling it (`in`): whether a block is rendered already, so a conversation whose blocks
    are not is rendered on a thread (WheelhouseApp.show_detail, #327). Its own lock: blocks
    are rendered on threads as on the loop."""

    def __init__(self, fn: Callable, size: int):
        self.fn, self.size, self.kept, self.lock = fn, size, collections.OrderedDict(), threading.Lock()
        self.misses = 0
        functools.update_wrapper(self, fn)

    def __contains__(self, args: tuple) -> bool:
        with self.lock:
            return args in self.kept

    def __call__(self, *args):
        with self.lock:
            if args in self.kept:
                self.kept.move_to_end(args)
                return self.kept[args]
        out = self.fn(*args)
        with self.lock:
            self.misses += 1
            self.kept[args] = out
            while len(self.kept) > self.size:
                self.kept.popitem(last=False)
        return out

    def cache_info(self):
        return functools._CacheInfo(0, self.misses, self.size, len(self.kept))

    def cache_clear(self) -> None:
        with self.lock:
            self.kept.clear()


# room for every live session's latest turns (a conversation shows up to 80 blocks): 2,048
# held about ten, so arrowing through forty sessions rendered every one again (#327)
BLOCKS_KEPT = 8192


def _block_strips(who: str, md: str, width: int, console) -> tuple[tuple[Strip, ...], tuple[str, ...], "docblocks.DocMap | None"]:
    """A block's lines as strips and as plain text (for selection), plus the gap after it,
    and for a doc its map: a doc is rendered block by block (docblocks), as Rich renders it
    whole, so a row maps to its source line and back."""
    if who == "doc":
        lines, doc_map = docblocks.render(md, VOICE[who], width, console)
    else:
        lines, doc_map = list(Segment.split_lines(_block_lines(who, md, width, console))), None
    lines = [clickable_ids(line) for line in lines] + [[]]
    return (tuple(Strip(line).crop_extend(0, width, None) for line in lines),
            tuple("".join(seg.text for seg in line).rstrip() for line in lines), doc_map)


_block_strips = Kept(_block_strips, BLOCKS_KEPT)
LINKED = ("claude", "you", "note", "doc")   # the blocks whose ids link (WheelhouseApp.link_ids, #274)


def clickable_ids(line: list[Segment]) -> list[Segment]:
    """A rendered line with each item's id linked by search.linked (a markdown link to
    search.LINK) a click going to the item (WheelhouseApp.go_to_item, #274), not a link the
    terminal would open; its look the markdown link's, as a doc's other links."""
    if not any(seg.style is not None and search.target(seg.style.link) for seg in line):
        return line
    out, made = [], {}
    for seg in line:
        if seg.style is not None and (to := search.target(seg.style.link)):
            if to not in made:   # one style for the id's every segment: hovered as one
                made[to] = Style.from_meta({"@click": f"app.go_to_item({to[0]!r}, {to[1]!r})"})
            seg = Segment(seg.text, seg.style.update_link(None) + made[to], seg.control)
        out.append(seg)
    return out


def agreed(a: list, b: list) -> int:
    """How many items a and b have in common from their starts."""
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


class Transcript(Widget, can_focus=False):
    """A conversation or a thread: one widget drawing cached lines, as Blocks does, and
    selectable. Drag selects, a double click a word (select_word), Ctrl+C copies (Textual's
    screen binding, which copies through the terminal: OSC 52, which Windows Terminal
    supports). Never focused (#77), as its answer box is, but a doc's (focusable=True), which
    has no box: there its keys scroll it and Ctrl+A selects it all."""
    ALLOW_SELECT = True
    DEFAULT_CSS = "Transcript { height: auto; }"
    BINDINGS = [Binding("ctrl+a", "select_all", "Select all", show=False)]

    class DocClicked(Message):
        """A click on the doc shown (not a drag, which selects), at a row: its editor opens
        there, or moves there if it's open (DocEditor)."""

        def __init__(self, view: "Transcript", row: int, at: Offset | None = None):
            super().__init__()
            self.view, self.row, self.at = view, row, at   # at: where on the screen (full_screen_soon)

    def __init__(self, placeholder: str = "", focusable: bool = False, **kwargs):
        super().__init__(**kwargs)
        self.can_focus = focusable
        self.blocks: list[tuple[str, str]] = [("note", placeholder)] if placeholder else []
        self._laid: tuple | None = None
        self.warm: set[tuple] = set()   # long doc blocks rendered on a thread, by (who, md, width)
        self.warming: set[tuple] = set()   # ... and those under way
        self.doc_key = None   # the doc shown (its session and ref), set by whoever shows one
        self.doc_path: str | None = None   # ... and its file's path
        self.doc_mtime: int | None = None   # ... and its mtime as read, a save's base (DocEditor.mtime)
        self.stand_in: tuple | None = None   # (doc_key, strips, texts): its last render, shown while the next one renders
        self.doc_at: tuple[int, docblocks.DocMap] | None = None   # the doc block's first row and map, as laid out
        self.on_laid: Callable[[], None] | None = None   # told once a doc rendered off the loop is laid out (DocEditor)

    def update(self, content: "Blocks | list[tuple[str, str]]", top: bool = False) -> None:
        """New blocks: something else's (top), shown from the top. Its own, scrolled up to read
        (not at the end, which follows), the block at the top of the view keeps its place on
        screen, whatever changed above it; if it changed itself (a reply growing as it streams,
        a queued answer sent), the nearest unchanged block above it does, so the reader's line
        stays put and what grew shows below it; with none above, the first unchanged block below
        it in the view. Found more than once (a block said twice, a run of the same tool line),
        the one followed by most of what followed it, then preceded by most of what preceded
        it, then the nearest. Never a heading or the note of more before it, which stay at the top
        as older turns are put under them (#347)."""
        old, laid, scroll = self.blocks, self._laid, self.parent
        self.blocks = content.blocks if isinstance(content, Blocks) else list(content)
        self.relaid()
        if top and isinstance(scroll, VerticalScroll):   # now, while the old blocks' height stands (#177):
            scroll.scroll_home(animate=False, immediate=True)   # left to a shrink's clamp, the thumb stays put
            scroll.at_end = False   # nor sent to its end by a resize as it lands (ConversationScroll, #200)
            return
        if not laid or not isinstance(scroll, VerticalScroll) or scroll.scroll_y >= scroll.max_scroll_y - 1:
            return
        width, starts, new = laid[0], laid[3], self.blocks
        top = bisect.bisect_right(starts, scroll.scroll_y) - 1
        bottom = bisect.bisect_left(starts, scroll.scroll_y + scroll.scrollable_content_region.height)
        for k in [top, *range(top - 1, -1, -1), *range(top + 1, bottom)]:
            if old[k][0] == "head" or old[k] == ("note", transcript.OLDER):   # above what's read: older pages land under them (#347)
                continue
            found = [i for i, b in enumerate(new) if b == old[k]]
            if found:
                at = max(found, key=lambda i: (agreed(old[k:], new[i:]), agreed(old[k::-1], new[i::-1]),
                                               -abs(i - k)))
                y = self._layout(width)[2][at] + scroll.scroll_y - starts[k]
                scroll.scroll_to(y=y, animate=False, immediate=y <= scroll.max_scroll_y)   # or once laid out
                return

    def relaid(self) -> None:
        """Its lines made again and drawn. A layout pass (the whole screen's: Screen._refresh_layout)
        only if its height changed, as its box then does: a row click showing a thread of the
        same height redraws the pane alone (#400)."""
        self._laid = None
        height = self.content_size.height
        self.refresh(layout=not height or len(self._layout(self.size.width)[0]) != height)

    def _layout(self, width: int) -> tuple[list[Strip], list[str], list[int]]:
        """Each line as a strip and as text, and the line each block starts on."""
        if self._laid is None or self._laid[0] != width:
            strips, texts, starts = [], [], []
            self.doc_at = None
            for who, md in self.blocks:
                if who == "doc" and len(md) > RENDER_OFF_LOOP and (who, md, width) not in self.warm:
                    self.render_off_loop((who, md, width))
                    if self.stand_in and self.stand_in[0] == self.doc_key:   # its last render meanwhile, not
                        s = tuple(line.crop_extend(0, width, None) for line in self.stand_in[1])   # a line: the place kept
                        t = self.stand_in[2]
                    else:   # its first show
                        s, t, _ = _block_strips(*RENDERING, width, self.app.console)
                else:
                    s, t, doc_map = _block_strips(who, md, width, self.app.console)
                    if who == "doc":
                        self.stand_in = (self.doc_key, s, t)
                        self.doc_at = (len(strips), doc_map)
                starts.append(len(strips))
                strips.extend(s)
                texts.extend(t)
            self._laid = (width, strips, texts, starts)
        return self._laid[1:]

    def line_at(self, y: int) -> int | None:
        """The source line (0-based) a row of the doc shown starts its block on, the nearest
        block's for a row between blocks or outside the doc (its heading above, say). None
        with no doc laid out, or while it renders off the loop."""
        self._layout(self.size.width)
        return None if self.doc_at is None else self.doc_at[1].line_at(y - self.doc_at[0])

    def row_of(self, line: int) -> int | None:
        """The row the block holding a source line (0-based) of the doc shown starts on, the
        nearest block's for a line between blocks. None as for line_at."""
        self._layout(self.size.width)
        if self.doc_at is None:
            return None
        row = self.doc_at[1].row_of(line)
        return None if row is None else self.doc_at[0] + row

    def block_rows(self, line: int) -> tuple[int, int] | None:
        """The rows [start, end) the block holding a source line of the doc shown is on, the
        nearest block's for a line between blocks; one row for a block that renders none.
        None as for line_at."""
        self._layout(self.size.width)
        if self.doc_at is None or (k := self.doc_at[1].block_at_line(line)) is None:
            return None
        start, end = self.doc_at[1].rows[k]
        if end <= start:
            row = self.row_of(line)
            return None if row is None else (row, row + 1)
        return self.doc_at[0] + start, self.doc_at[0] + end

    def on_click(self, event: events.Click) -> None:
        """A click on a doc (a left click, not one ending a drag, which leaves a selection)
        opens its editor there. The event goes on: a double click still selects a word."""
        if self.doc_at is not None and event.button == 1 and event.chain == 1 and self.text_selection is None \
                and "@click" not in event.style.meta:   # an item's id (#274): the item, not the editor
            self.post_message(self.DocClicked(self, event.y, event.screen_offset))

    def render_off_loop(self, key: tuple) -> None:
        """A long doc block rendered at a width on a thread (_block_strips keeps it), then laid
        out on the loop (rendered); once only for each, however often it's asked for."""
        if key in self.warming:
            return
        self.warming.add(key)
        console = self.app.console

        def work() -> None:
            _block_strips(*key, console)
            self.app.call_from_thread(self.rendered, key)
        self.run_worker(work, thread=True, group="render", exit_on_error=False)

    def rendered(self, key: tuple) -> None:
        """A block rendered off the loop: shown, unless the blocks have moved on since it was
        asked for, or the width (a resize, a splitter dragged), when it's dropped and the block
        laid out again, which asks for it at the new width."""
        self.warming.discard(key)
        who, md, width = key
        if (who, md) not in self.blocks:
            return
        if width == self.size.width:
            self.warm = {k for k in self.warm if (k[0], k[1]) in self.blocks} | {key}
        scroll, before = self.parent, len(self._laid[1]) if self._laid else 0
        y = scroll.scroll_y if isinstance(scroll, VerticalScroll) else 0
        self.relaid()   # at another width, laid out again, which asks for this one
        if y and before and y >= scroll.max_scroll_y - 1:   # read to its end: kept there (#200)
            self.call_after_refresh(scroll.scroll_end, animate=False)
        elif y and before:   # the reading place kept, in proportion if the doc's length changed
            after = len(self._layout(self.size.width)[0])
            target = round(y * after / before)
            self.call_after_refresh(scroll.scroll_to, y=target, animate=False)
        if self.on_laid is not None:   # after the place kept, so what it anchors wins
            self.call_after_refresh(self.on_laid)

    def get_content_width(self, container, viewport) -> int:
        return container.width

    def get_content_height(self, container, viewport, width: int) -> int:
        return len(self._layout(width)[0])

    def render_line(self, y: int) -> Strip:
        width = self.size.width
        strips, texts, _ = self._layout(width)
        if y >= len(strips):
            return Strip.blank(width, self.rich_style)
        strip = strips[y]
        selection = self.text_selection
        if selection is not None and (span := selection.get_span(y)) is not None:
            text = texts[y]
            start, end = span
            end = len(text) if end == -1 else min(end, len(text))
            a, b = cell_len(text[:start]), cell_len(text[:end])
            if b > a:
                left, mid, right = strip.divide([a, b, strip.cell_length])
                style = self.screen.get_component_rich_style("screen--selection")
                mid = Strip(Segment.apply_style(list(mid), post_style=style), mid.cell_length)
                strip = Strip.join([left, mid, right])
        return strip.apply_offsets(0, y)

    def get_selection(self, selection) -> tuple[str, str] | None:
        width = self.size.width
        if not width:
            return None
        return selection.extract("\n".join(self._layout(width)[1])), "\n"

    def selection_updated(self, selection) -> None:
        self.refresh()

    def action_select_all(self) -> None:
        self.text_select_all()


WORD = re.compile(r"\w+|\s+|.")   # what a double click selects: a word, a run of spaces, or one other character


def select_word(screen: Screen, x: int, y: int) -> None:
    """A double click at (x, y) on the screen: the word under it selected, as in an editor or
    a terminal. Textual's own double click selects the whole widget, already done when this
    runs (it's the widget's, this the app's), so this narrows it, and only then: a widget it
    left alone (not selectable) stays so. Past a line's end, nothing is selected. An answer
    box keeps a selection of its own, in its text, about where the click put its cursor."""
    widget, at = screen.get_widget_and_offset_at(x, y)
    if widget is None or widget not in screen.selections:
        return
    if isinstance(widget, TextArea):   # no offsets in what it draws: its cursor is where the click was
        row, col = widget.cursor_location
        found = next((m for m in WORD.finditer(widget.document.get_line(row)) if m.start() <= col < m.end()), None)
        screen.clear_selection()
        if found:
            widget.selection = Span((row, found.start()), (row, found.end()))
        return
    if at is None:
        return
    got = widget.get_selection(SELECT_ALL)
    lines = got[0].splitlines() if got else []
    line = lines[at.y] if at.y < len(lines) else ""
    found = next((m for m in WORD.finditer(line) if m.start() <= at.x < m.end()), None)
    screen.selections = {widget: Selection(Offset(found.start(), at.y), Offset(found.end(), at.y))} if found else {}


BLANK = "\x00blank"   # a blank row's key, with its place after it: no session id or item key starts so


class Sink:
    """A list's rows that change sides, from its top to its foot or back (an item settling, a
    session parked), fall or rise there over SECONDS rather than jump (T66, T71); anything
    else jumps, as it always has. lay takes the list's final order, its rows on top first,
    then those sunk to the foot, and gives the rows to show now, None for a blank row. With
    room, the visible rows, the sunk ones sit at the foot of those, below a gap. Its timer
    runs only while a move does: nothing runs while nothing moves."""
    SECONDS = 0.4
    FRAME = 1 / 30
    now = staticmethod(time.monotonic)   # the clock a move is timed by: a test runs it on its own

    def __init__(self, repaint):
        self.repaint = repaint   # the list's paint, which lays it again: each frame
        self.to: dict[str, int] | None = None   # each key's slot, the move's end: what the cursor keys act in (SinkList)
        self.sunk: set[str] | None = None   # those sunk at the last lay; None: the next lay jumps
        self.move: tuple[dict[str, float], float] | None = None   # each key's slot at the start, and when
        self.timer = None

    def lay(self, app, keys: list[str], sunk: set[str], room: int = 0) -> list[str | None]:
        top = sum(k not in sunk for k in keys)
        foot = max(top, room - (len(keys) - top))
        to = {k: i if i < top else foot + i - top for i, k in enumerate(keys)}
        moved = self.sunk is not None and any(k in self.to and (k in sunk) != (k in self.sunk) for k in keys)
        if moved or (self.move and to != self.to):   # from wherever each row shows now
            now = self.now()
            self.move = (self.at(now), now)
            if self.timer is None:
                self.timer = app.set_interval(self.FRAME, self.repaint)
        self.to, self.sunk = to, set(sunk)
        return self.frame()

    def at(self, now: float) -> dict[str, float]:
        """Each key's slot now: falling with gravity, rising as if thrown up."""
        if self.move is None:
            return dict(self.to or {})
        start, began = self.move
        t = min(1.0, (now - began) / self.SECONDS)
        out = {}
        for k, end in self.to.items():
            a = start.get(k, end)
            out[k] = a + (end - a) * (t * t if end > a else 1 - (1 - t) ** 2)
        return out

    def frame(self) -> list[str | None]:
        now = self.now()
        if self.move and now - self.move[1] >= self.SECONDS:
            self.jump(keep=True)
        slots = self.at(now)
        rows: list[str | None] = []
        # never two in one slot. Whole slots passed, so each row moves one way only, never back
        for k in sorted(slots, key=lambda k: (slots[k], self.to[k])):
            rows += [None] * max(0, int(slots[k]) - len(rows)) + [k]
        return rows

    def jump(self, keep: bool = False) -> None:
        """No move under way, and none for the next lay unless keep: Delete's change lands at once
        (D33). The final order stays until then: a row Delete takes goes from its place there."""
        self.move = None
        if self.timer is not None:
            self.timer.stop()
            self.timer = None
        if not keep:
            self.sunk = None


class SinkList(RowTips, KeepColours, DataTable):
    """A list a Sink lays. Every key that moves its cursor (Up, Down, PageUp, PageDown,
    Ctrl+Home, Ctrl+End, the item list's Shift+Up and Shift+Down) acts in its final order
    (final), never a moving frame's, so keys typed during a move act as they would after it;
    the cursor steps off a blank row the way it was going. Home and End scroll sideways."""

    BINDINGS = [Binding("alt+up", "move_row(-1)", "Move up", show=False),
                Binding("alt+down", "move_row(1)", "Move down", show=False)]
    DROP_UNDER, DROP_OVER = Style(underline=True), Style(overline=True)
    CREEP = 0.05   # seconds between rows, while a drag holds the pointer at an edge

    pass_style: Style | None = None   # the table's style for the lines being drawn (render_lines)

    def render_lines(self, crop: Region) -> list[Strip]:
        """As DataTable draws them, its style worked out once for the lines, not once a line:
        DOMNode.rich_style walks every ancestor's styles uncached, and an eye frame draws
        a line for each busy row (#385)."""
        with self.styled():
            return super().render_lines(crop)

    @contextlib.contextmanager
    def styled(self):
        """The table's style worked out once for the lines drawn within (render_lines, RowCells)."""
        if self.pass_style is not None:
            yield
            return
        self.pass_style = DataTable.rich_style.fget(self)
        try:
            yield
        finally:
            self.pass_style = None

    @property
    def rich_style(self) -> Style:
        return DataTable.rich_style.fget(self) if self.pass_style is None else self.pass_style

    def __init__(self, **kwargs):
        self.blank_lines: LRUCache[tuple, Strip] = LRUCache(1000)   # _render_line
        super().__init__(**kwargs)
        self.sink: Sink | None = None
        # a drag (T114): the rows that can be dragged, and those that go with the one above
        # (an item's children); the press, the row dragged, where it would drop (before, after)
        # and the line marking it (row, over), the pointer, and whether the next click is the drag's
        self.draggable: set[str] = set()
        self.followers: set[str] = set()
        self.press: tuple[str, int] | None = None
        self.dragging: str | None = None
        self.drop_at: tuple | None = None
        self.drop_line: tuple[int, bool] | None = None
        self.pointer_y = 0
        self.creeping = None
        self.dragged = False

    # dragging a row (T114): within its group a sort stays, across groups ordering goes off (ordering.py)

    def units(self) -> list[tuple[str, int, int]]:
        """What a drag moves, in order: each draggable row's key, its first row and its last,
        its children's (followers) included."""
        out: list[list] = []
        for i, k in enumerate(self.keys()):
            if k in self.draggable:
                out.append([k, i, i])
            elif k in self.followers and out and out[-1][2] == i - 1:
                out[-1][2] = i
        return [tuple(u) for u in out]

    def target(self, row: int, moved: str) -> tuple | None:
        """Where a drag pointing at `row` drops `moved`: (before, after), one a unit's key and
        the other None; None where it already is."""
        units = self.units()
        keys = [k for k, _, _ in units]
        if moved not in keys:
            return None
        at = next((n for n, (_, a, b) in enumerate(units) if a <= row <= b), None)
        if at is None:   # a row no drag moves (a gap, a session's subagents): the unit above it
            above = [n for n, (_, a, _) in enumerate(units) if a <= row]
            at = above[-1] if above else 0
        here = keys.index(moved)
        if at == here:
            return None
        return (keys[at], None) if at < here else (None, keys[at])

    def line_for(self, at: tuple | None) -> tuple[int, bool] | None:
        """The line marking a drop: under the row above the gap, or over the first row."""
        if at is None:
            return None
        spans = {k: (a, b) for k, a, b in self.units()}
        before, after = at
        if after is not None:
            return spans[after][1], False
        first = spans[before][0]
        return (first - 1, False) if first > 0 else (first, True)

    def row_at(self, screen_y: int) -> int:
        header = self.header_height if self.show_header else 0
        line = screen_y - self.content_region.y - header + int(self.scroll_y)
        return max(0, min(line, self.row_count - 1))

    def edge(self) -> int:
        """-1 with the pointer on the header or above, 1 on the last line or below: scroll there."""
        top = self.content_region.y + (self.header_height if self.show_header else 0)
        bottom = self.scrollable_content_region.y + self.scrollable_content_region.height - 1
        return -1 if self.pointer_y < top else 1 if self.pointer_y >= bottom else 0

    def aim(self) -> None:
        at = self.target(self.row_at(self.pointer_y), self.dragging)
        if at != self.drop_at:
            self.drop_at, self.drop_line = at, self.line_for(at)
            self.refresh()

    def creep(self) -> None:
        if self.dragging is None or not (step := self.edge()):
            return
        self.scroll_relative(y=step, animate=False)
        self.aim()

    def _on_mouse_down(self, event) -> None:
        self.dragged = False
        meta = event.style.meta
        row = meta.get("row", -1)
        self.press = None
        if event.button != 1 or event.ctrl or event.shift or event.meta or "toggle" in meta:
            return
        if 0 <= row < self.row_count and (key := self.keys()[row]) in self.draggable:
            self.press = (key, event.screen_y)

    def _on_mouse_move(self, event) -> None:
        if self.press is None:
            return
        if not event.button:   # the release never arrived (outside the terminal, say): nothing moves
            self.end_drag(drop=False)
            return
        key, y = self.press
        if self.dragging is None:
            if event.screen_y == y:   # not yet off its row: still a click
                return
            self.dragging = key
            self.capture_mouse()
        self.pointer_y = event.screen_y
        self.aim()
        if self.edge() and self.creeping is None:
            self.creeping = self.set_interval(self.CREEP, self.creep)

    def _on_mouse_up(self, event) -> None:
        if self.dragging is not None:
            self.end_drag(drop=True)
        self.press = None

    def end_drag(self, drop: bool) -> None:
        moved, at = self.dragging, self.drop_at
        self.press = self.dragging = self.drop_at = self.drop_line = None
        if self.creeping is not None:
            self.creeping.stop()
            self.creeping = None
        self.release_mouse()
        self.dragged = moved is not None   # the click Textual makes of the release is the drag's
        self.refresh()
        if drop and moved is not None and at is not None:
            self.app.drop_row(self, moved, *at)

    def swallowed(self, event) -> bool:
        """The click after a drag's release: it selects and opens nothing."""
        if not self.dragged:
            return False
        self.dragged = False
        event.prevent_default()
        event.stop()
        return True

    def action_move_row(self, step: int) -> None:
        """Alt+Up and Alt+Down: the highlighted row one place up or down, as a drag would."""
        if not self.show_cursor:
            return
        keys = [k for k, _, _ in self.units()]
        here = self.cursor_key()
        if here not in keys or not 0 <= (j := keys.index(here) + step) < len(keys):
            return
        self.app.drop_row(self, here, *((keys[j], None) if step < 0 else (None, keys[j])))

    def keys(self) -> list[str]:
        return [r.key.value for r in self.ordered_rows]

    def cursor_key(self) -> str | None:
        return self._row_locations.get_key(self.cursor_row).value if 0 <= self.cursor_row < self.row_count else None

    def final(self) -> list[str | None]:
        """The rows as they stand once any move has ended, a key or None for a blank: the
        frame shown, but for a move under way."""
        to = self.sink and self.sink.to
        if not to or any(k not in self.rows for k in to):
            return [None if self.blank(i) else k for i, k in enumerate(self.keys())]
        rows: list[str | None] = [None] * (max(to.values()) + 1)
        for k, slot in to.items():
            rows[slot] = k
        return rows

    def final_row(self) -> int:
        """The cursor's row in the final order: where its row goes once any move has ended."""
        rows, here = self.final(), self.cursor_key()
        return rows.index(here) if here in rows else self.cursor_row

    def go(self, where, page: int = 0) -> None:
        """The cursor to where(row, rows) in the final order, from its own row there, on that
        key's row in the frame; scrolled a page first for PageUp and PageDown, as DataTable's."""
        rows = self.final()
        if not any(rows):
            return
        here = self.cursor_key()
        i = rows.index(here) if here in rows else min(self.cursor_row, len(rows) - 1)
        j = max(0, min(where(i, len(rows)), len(rows) - 1))
        down, up = range(j, len(rows)), range(j, -1, -1)
        j = next(n for n in (*(down if j >= i else up), *(up if j >= i else down)) if rows[n])
        self._set_hover_cursor(False)
        if page:
            self.scroll_relative(y=page, animate=False, force=True)
        self.cursor_coordinate = Coordinate(self.get_row_index(rows[j]), self.cursor_column)

    def page(self) -> int:
        return self.scrollable_content_region.height - (self.header_height if self.show_header else 0)

    def action_cursor_up(self) -> None:
        self.go(lambda i, n: i - 1)

    def action_cursor_down(self) -> None:
        self.go(lambda i, n: i + 1)

    def action_page_up(self) -> None:
        self.go(lambda i, n: i - self.page(), -self.page())

    def action_page_down(self) -> None:
        self.go(lambda i, n: i + self.page(), self.page())

    def action_scroll_top(self) -> None:
        self.go(lambda i, n: 0)

    def action_scroll_bottom(self) -> None:
        self.go(lambda i, n: n - 1)

    def cell_styles(self, is_header_cell: bool, is_row_label_cell: bool, is_fixed_style_cell: bool,
                    hover: bool, cursor: bool, *rest) -> tuple[Style, Style]:
        """With the cursor hidden (the session list with none selected, #16) no row is the
        cursor's, but the mouse's is still shaded, where DataTable would shade none. Its cells
        keep their own colours under either (KeepColours)."""
        if not rest[0]:   # show_cursor
            cursor, rest = False, (True, *rest[1:])
        return super().cell_styles(is_header_cell, is_row_label_cell, is_fixed_style_cell, hover, cursor, *rest)

    def blank(self, row: int) -> bool:
        """Whether a row is a blank (Sink), by its key straight from the row's place: asked at
        every add_row (validate_cursor_coordinate), where ordered_rows, rebuilt after each add,
        made a table's fill take time in the square of its rows (#327)."""
        return 0 <= row < self.row_count and self._row_locations.get_key(row).value.startswith(BLANK)

    def _render_line(self, y: int, x1: int, x2: int, base_style: Style) -> Strip:
        """The line, and under a drag the line marking where it would drop (drop_line)."""
        strip = self._kept_line(y, x1, x2, base_style)
        if self.drop_line is None:
            return strip
        try:
            row_key, line = self._get_offsets(y)
        except LookupError:
            return strip
        row, over = self.drop_line
        if row_key is not self._header_row_key and self._row_locations.get(row_key) == row:
            strip = strip.apply_style(self.DROP_OVER if over else self.DROP_UNDER)
        return strip

    def _kept_line(self, y: int, x1: int, x2: int, base_style: Style) -> Strip:
        """DataTable's line, kept by whether the cursor and the mouse are on its row, not by
        where they are, as DataTable keeps it: a cursor move draws again the two rows it
        leaves and lands on, not every row. In DataTable's own line cache, which it clears
        whenever its looks or its data change. A blank row (Sink), most of the session
        list's, is kept apart, by its place and the columns' widths, as a change to the
        data leaves it as it was: a rebuild draws again the real rows alone."""
        try:
            row_key, _ = self._get_offsets(y)
        except LookupError:
            return super()._render_line(y, x1, x2, base_style)
        if self.cursor_type != "row":
            return super()._render_line(y, x1, x2, base_style)
        row = -1 if row_key is self._header_row_key else self._row_locations.get(row_key)
        state = (x1, x2, self.size.width, self.cursor_coordinate.row == row, self.hover_coordinate.row == row,
                 base_style, self.show_cursor, self._show_hover_cursor, self._pseudo_class_state)
        if row >= 0 and row_key.value.startswith(BLANK):
            cache, key = self.blank_lines, (row, tuple(c.get_render_width(self) for c in self.ordered_columns), *state)
        else:
            cache, key = self._line_cache, ("row", y, self._update_count, *state)
        strip = cache.get(key)
        if strip is None:
            strip = cache[key] = super()._render_line(y, x1, x2, base_style)
        return strip

    def notify_style_update(self) -> None:
        self.blank_lines.clear()
        super().notify_style_update()

    def _clear_caches(self) -> None:
        """DataTable's caches and the blank rows' with them, for a look their key leaves out
        (zebra stripes, fixed rows)."""
        self.blank_lines.clear()
        super()._clear_caches()

    def clear(self, columns: bool = False) -> Self:
        """The blank rows' lines are kept: they go by their place and the columns' widths, not
        the rows, so a rebuild (fill) draws again the real rows alone. The session list is
        rebuilt at a cursor move to a session whose info is another height (on_resize)."""
        kept, self.blank_lines = self.blank_lines, LRUCache(1000)   # what _clear_caches clears
        super().clear(columns)
        self.blank_lines = kept
        return self

    def validate_cursor_coordinate(self, value: Coordinate) -> Coordinate:
        value = super().validate_cursor_coordinate(value)
        if not self.blank(value.row):
            return value
        ahead = value.row >= self.cursor_coordinate.row
        down, up = range(value.row, self.row_count), range(value.row, -1, -1)
        row = next((i for i in (*(down if ahead else up), *(up if ahead else down)) if not self.blank(i)), value.row)
        return Coordinate(row, value.column)


async def select_now(table: DataTable) -> None:
    """Enter on a list: its row is selected as the key arrives (take_key), not posted, where
    the keys typed behind Enter would act before what it opens."""
    if table.row_count:
        row = table.cursor_row
        await table.app._dispatch_message(DataTable.RowSelected(table, row, table.coordinate_to_cell_key((row, 0)).row_key))


class RowCells(Widget):
    """A window over a few of the session list's cells, one column of them on every row: the
    busy rows' eyes, or their dots (#385). It draws exactly what the list draws beneath it,
    each line the list's own (DataTable.render_line) cut to the window's cells, so it can never
    show the list wrongly, wherever it sits: the cursor's and the pointer's colours, a drag's
    drop line, a dimmed row, all come from the list. An animation frame refreshes the window
    alone (SessionList.sweep), a few short lines, where refreshing the list drew its rows
    again, whole, through DataTable. The pointer passes through it to the list (repaint.py)."""

    DEFAULT_CSS = "RowCells { layer: cells; position: absolute; width: 1; height: 1; display: none; }"
    pass_through = True   # the pointer's widget is the list beneath (repaint.get_widget_at)

    def __init__(self, column: str, **kwargs):
        super().__init__(**kwargs)
        self.column = column   # "eye" or "dot" (SessionList.cell_spans)
        self.table: "SessionList | None" = None
        self.kept: dict[tuple, Strip] = {}   # its lines as drawn, by line and look (render_lines)
        self.kept_for = -1   # the list's drawing (SessionList.drawn) they were drawn from

    def render_lines(self, crop: Region) -> list[Strip]:
        """Its lines, each drawn once for each look of its cells: the eye's eight places, or the
        dot's two shades, while the list draws nothing new (SessionList.drawn). So a frame
        costs a lookup a line; the list's own line is asked for only when the list changed."""
        table = self.table
        if table is None:
            return super().render_lines(crop)
        self._dirty_regions.clear()   # Widget.render_line's whole render, never used while this draws
        if table.drawn != self.kept_for:
            self.kept.clear()
            self.kept_for = table.drawn
        look = eye_at(table.eye_frame, table.EYE) if self.column == "eye" else dot_dimmed(table.eye_frame)
        offset = self.region.offset - table.region.offset
        keys = [(y, look, offset, self.size.width) for y in crop.line_range]
        if missing := [k for k in keys if k not in self.kept]:
            filters, background = self.get_line_filters(), self.background_colors[1]
            with table.styled():   # the list's style worked out once for these lines, not per line
                for key in missing:
                    strip = self.render_line(key[0])
                    for line_filter in filters:   # as Textual's styles cache does for every widget
                        strip = strip.apply_filter(line_filter, background)
                    self.kept[key] = strip
        strips = [self.kept[k] for k in keys]
        if crop.column_span != (0, self.size.width):
            strips = [strip.crop(*crop.column_span) for strip in strips]
        return strips

    def render_line(self, y: int) -> Strip:
        table, width = self.table, self.size.width
        if table is None:
            return Strip.blank(width)
        dx, dy = self.region.offset - table.region.offset
        if not 0 <= y + dy < table.size.height:
            return Strip.blank(width)
        return table.render_line(y + dy).crop(dx, dx + width)


class SessionList(SinkList):
    """The inbox's sessions. One click selects a row: a plain table selects only on a second
    click, the first just moving the cursor there. A single click on the selected row, or on
    the list's title past its sortable columns, unselects it (the inbox shows every session's items, as Esc), and with none selected the
    highlight is hidden (show_cursor) until a click, Enter or a key that moves it picks one
    (reveal). The buttons under it act on the highlighted row; Tab reaches them only after
    the items and the answer box (#77), so these keys press them too."""

    # E, S and Shift+S (End, Restore and Restore all before Forget and Relaunch took them
    # over) are bound to nothing for a release, so muscle memory does nothing rather than
    # something new. Delete and Backspace forget, as they close an item in the item list
    BINDINGS = [Binding("alt+r", "app.press('rename')", "Rename", show=False),
                Binding("alt+l", "app.press('relaunch')", "Relaunch", show=False),
                Binding("alt+p", "app.press('park')", "Park", show=False),
                Binding("alt+k", "app.press('fork')", "Fork", show=False),
                Binding("delete", "app.press('end')", "Forget", show=False),
                Binding("backspace", "app.press('end')", "Forget", show=False)]

    EYE = 8   # the Cylon eye's width (cylon)
    NAME_MIN = 6   # a name's fewest cells, ⟳ and all, however narrow the pane (name_room)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.eyes: set[str] = set()   # the busy sessions' rows, whose eye cell paint_sessions leaves blank
        self.blue: set[str] = set()   # of those, the rows in an operation: their eye is blue (#150, #249)
        self.eye_frame = 0
        self.swept: tuple | None = None   # the busy rows and the eye's place as last drawn again (sweep)
        self.blinked = False   # whether the busy rows' dots were last drawn dimmed (sweep)
        self.eyed: dict[tuple, tuple[Strip, Strip]] = {}   # busy rows' lines as drawn, eye and all (_render_line)
        self.placed: dict | None = None   # each window's place as last put there (place_cells)
        self.placing = False   # a place_cells asked for and not yet run

    cells: tuple = ()   # the windows over the eyes and the dots (RowCells), once mounted (watch)
    drawn = 0   # counts the list's refreshes: the windows' kept lines are good while it stands (RowCells)

    def watch(self, *cells: RowCells) -> None:
        """The windows that draw the animated cells over the list (RowCells)."""
        for window in cells:
            window.table = self
        self.cells = cells
        self.place_cells()

    def cell_spans(self) -> dict[str, Region | None]:
        """Where each window goes, in the list's own lines and columns as in sight: the eyes' cells
        and the dots', on every row below the header, cut to what is in sight. None with no
        busy row (nothing animates, and the list draws its cells itself) or nothing in sight."""
        spans: dict[str, Region | None] = {"eye": None, "dot": None}
        if not self.eyes or len(self.columns) < 2 or not self.region.area:
            return spans
        view = self.scrollable_content_region.translate(-self.region.offset)   # in sight, scrollbars aside
        top = view.y + (self.header_height if self.show_header else 0)
        *before, _ = self.ordered_columns
        x = self.cell_padding - round(self.scroll_x)
        for name, left, width in (("dot", x, 1), ("eye", x + sum(c.get_render_width(self) for c in before), self.EYE)):
            span = Region(view.x + left, top, width, view.bottom - top).intersection(view)
            spans[name] = span if span.area else None
        return spans

    def place_cells(self) -> None:
        """Each window put over its cells (cell_spans), or hidden. Only when that changes: a
        move or a resize lays the screen out again. Where a window is hidden, or yet to land, the
        list draws its cells itself (sweep), so a window late to its place is never wrong."""
        self.placing = False
        if not self.cells or self.parent is None:
            return
        spans = self.cell_spans()
        if spans == self.placed:
            return
        self.placed = spans
        origin = self.region.offset - self.parent.content_region.offset
        for window in self.cells:
            span = spans.get(window.column)
            window.display = span is not None
            if span is not None:
                window.styles.offset = (origin.x + span.x, origin.y + span.y)
                window.styles.width, window.styles.height = span.width, span.height

    def render_lines(self, crop: Region) -> list[Strip]:
        """As SinkList draws them, and the windows moved after the draw when the list has moved
        under them: a scroll sideways, a column widened, a resize, all draw the list again."""
        if self.cells and not self.placing and self.cell_spans() != self.placed:
            self.placing = True
            self.call_later(self.place_cells)
        return super().render_lines(crop)

    def refresh(self, *regions: Region, repaint: bool = True, layout: bool = False, recompose: bool = False) -> Self:
        """The list drawn again, and the windows over it with it, as they show what it draws
        (RowCells): a few short lines each. Not their place, which render_lines keeps."""
        super().refresh(*regions, repaint=repaint, layout=layout, recompose=recompose)
        self.drawn += 1
        for window in self.cells:
            if not window.display:
                continue
            if not regions:
                window.refresh()
                continue
            at = Region(*(window.region.offset - self.region.offset), *window.size)
            if parts := [part.translate(-at.offset) for r in regions if (part := r.intersection(at))]:
                window.refresh(*parts)   # the window's part of what the list draws again
        return self

    def name_room(self, rows: list[tuple]) -> int:
        """The cells a name may have, ⟳ and all: the pane's width less every other column's as
        it will be drawn, padding and all. Those only grow (DataTable keeps a column's widest),
        so this is the least the name can be left with: ?, D and ✉ always in sight (#51)."""
        others = [max([c.content_width, *(cell_width(cells[i]) for cells in rows)])
                  for i, c in enumerate(self.ordered_columns) if i != 1]
        room = self.scrollable_content_region.width - sum(others) - 2 * self.cell_padding * len(self.ordered_columns)
        return max(room, self.NAME_MIN)

    def sweep(self, frame: int) -> None:
        """The busy rows' eyes to `frame`: drawn over their blank cell as each line is drawn
        (_render_line), and those rows alone drawn again. Never in the table's data, where
        each change would draw every row again: DataTable's caches key on its count of them.
        Not if the eyes are where they were last drawn, on the same rows: a frame can leave them there.
        On the same rows, only the eye's cells that look different are drawn again (eye_change),
        a few of its eight (#385). Their dots flash the same way (dot_dimmed): with the eyes
        still, only the dots' cells drawn again."""
        self.eye_frame = frame
        swept = (frozenset(self.eyes), frozenset(self.blue), eye_at(frame, self.EYE))   # a row the table draws anew, it draws as it is
        blinked = dot_dimmed(frame)
        if swept == self.swept and blinked == self.blinked:
            return
        was, moved, flashed = self.swept, swept != self.swept, blinked != self.blinked
        if was is None or was[:2] != swept[:2]:
            self.drawn += 1   # other rows busy or blue: the windows' kept lines go (RowCells)
        self.swept, self.blinked = swept, blinked
        cells = eye_change(was[2], swept[2], self.EYE) if moved and was is not None and was[:2] == swept[:2] else None
        eye = len(self.columns) - 1   # the eye's cell, the last (_render_line): its cells alone drawn again (#327)
        drawn = []
        for sid in self.eyes:
            if sid in self.rows:
                row = self.get_row_index(sid)
                if moved:
                    cell = self._get_cell_region(Coordinate(row, eye))
                    first, last = cells or (0, self.EYE)
                    drawn.append(Region(cell.x + self.cell_padding + first, cell.y, last - first, 1))
                if flashed:
                    cell = self._get_cell_region(Coordinate(row, 0))
                    drawn.append(Region(cell.x + self.cell_padding, cell.y, 1, 1))   # the dot's one cell
        self.draw_again(drawn)

    def draw_again(self, regions: list[Region]) -> None:
        """The table's `regions` (cells, as DataTable._refresh_region takes them) drawn again,
        those in sight: by the window over them (RowCells), which draws a few cells, else by
        the list, whose rows DataTable draws again whole. One refresh each: each refresh
        empties the widget's caches (#385)."""
        window, offset = self.window_region, self.scroll_offset
        shown = [r.translate(-offset) for r in regions if window.overlaps(r)]
        over = [(w, Region(*(w.region.offset - self.region.offset), *w.size)) for w in self.cells if w.display and w.size.area]
        mine, theirs = [], {}
        for r in shown:
            w, at = next(((w, at) for w, at in over if at.contains_region(r)), (None, None))
            if w is None:
                mine.append(r)
            else:
                theirs.setdefault(w, []).append(r.translate(-at.offset))
        for w, rs in theirs.items():
            w.refresh(*rs)
        if mine:
            self.refresh(*mine)

    def _render_line(self, y: int, x1: int, x2: int, base_style: Style) -> Strip:
        """The line as DataTable draws it, with a busy row's eye over its blank cell, and its
        dot dimmed on alternate half seconds (sweep)."""
        strip = super()._render_line(y, x1, x2, base_style)
        if not self.eyes or not self.columns:
            return strip
        try:
            row_key, line = self._get_offsets(y)
        except LookupError:
            return strip
        if line or row_key.value not in self.eyes:
            return strip
        # the line as the table drew it (its cache gives the same strip while nothing else
        # changed: the cursor, the pointer, the data) with the eye where it is: each eye frame
        # draws a row again, and building the eye each time was most of what a frame cost (#385)
        key = (id(strip), eye_at(self.eye_frame, self.EYE), row_key.value in self.blue, dot_dimmed(self.eye_frame), self.show_cursor)
        kept = self.eyed.get(key)
        if kept is not None and kept[0] is strip:
            return kept[1]
        if len(self.eyed) > 4 * self.EYE * max(len(self.eyes), 1):
            self.eyed.clear()
        drawn = self.eye_line(strip, row_key, x1)
        self.eyed[key] = (strip, drawn)
        return drawn

    def eye_line(self, strip: Strip, row_key, x1: int) -> Strip:
        """A busy row's line as the table drew it, with its eye and its dot (_render_line)."""
        if dot_dimmed(self.eye_frame):
            strip = self.dim_dot(strip, x1)
        *before, _ = self.ordered_columns
        x = sum(c.get_render_width(self) for c in before) + self.cell_padding - x1
        lo, hi = max(0, x), min(strip.cell_length, x + self.EYE)
        if lo >= hi:   # scrolled out of sight
            return strip
        # as DataTable draws a cell: its row's style, the eye's own, then the cursor's or the
        # mouse's colours where they come first (the blank cell under it has the first and last)
        row = self._row_locations.get(row_key)
        _, post = self._get_styles_to_render_cell(
            False, False, False, self.hover_coordinate.row == row, self.cursor_coordinate.row == row,
            self.show_cursor, self._show_hover_cursor, self.cursor_foreground_priority == "css",
            self.cursor_background_priority == "css")
        under = next(iter(strip.crop(lo, lo + 1)), None)
        base = under.style if under is not None and under.style else Style()
        eye = Strip([Segment(seg.text, base + seg.style + post) for seg in cylon(self.eye_frame, colours=EYE_BLUE if row_key.value in self.blue else EYE_RED).render(self.app.console)]).simplify()
        return Strip.join([strip.crop(0, lo), eye.crop(lo - x, hi - x), strip.crop(hi)])

    def dim_dot(self, strip: Strip, x1: int) -> Strip:
        """The line with its dot, the first column's one cell, in its colour dimmed."""
        x = self.cell_padding - x1
        if not 0 <= x < strip.cell_length:   # scrolled out of sight
            return strip
        dot = next(iter(strip.crop(x, x + 1)), None)
        if dot is None or not (dot.style and dot.style.color):
            return strip
        return Strip.join([strip.crop(0, x), Strip([Segment(dot.text, dimmed(dot.style))]), strip.crop(x + 1)])

    def reveal(self) -> str | None:
        """With none selected, the session a key picks: the one last followed if it's still
        listed, else the first. The cursor moved there unseen, so nothing settles it as the
        person's move; the caller follows it."""
        rows = self.final()
        last = self.app.followed
        key = last if last and last in rows else next((k for k in rows if k), None)   # a blank row is None
        if key is not None:
            with self.prevent(DataTable.RowHighlighted):
                self.move_cursor(row=self.get_row_index(key), animate=False)
        return key

    def go(self, where, page: int = 0) -> None:
        if self.show_cursor:
            super().go(where, page)
        elif key := self.reveal():   # none selected: a key that moves the highlight brings it back, followed
            self.app.follow(key)

    async def action_select_cursor(self) -> None:
        if self.show_cursor or self.reveal():   # none selected: Enter picks as a moving key does
            await select_now(self)

    def on_resize(self) -> None:
        if getattr(self.app, "session_list", None) is self:   # its room: the parked sessions keep to its foot
            self.app.paint_sessions()

    def watch_show_horizontal_scrollbar(self, shown: bool) -> None:
        self.on_resize()   # a long name's scrollbar takes the room's last line

    def _on_mouse_move(self, event) -> None:
        # as _on_click, DataTable's runs after this one: it moves the mouse's shade only while
        # the cursor shows, so with none selected it is moved here, a hint that a click selects
        meta = event.style.meta
        if not self.show_cursor and "row" in meta and "column" in meta:
            self.hover_coordinate = Coordinate(meta["row"], meta["column"])

    async def _on_click(self, event) -> None:
        # Textual runs every class's _on_click in turn, DataTable's after this one, so don't
        # call it here too: that made one click select twice and open two relaunch prompts
        if self.swallowed(event):
            return
        row = event.style.meta.get("row", -1)
        if row == -1 and event.style.meta.get("column", -1) < len(ordering.SESSION_COLUMNS):   # a sort (sort_by)
            return
        if self.blank(row):   # the gap above the parked sessions
            event.prevent_default()
            return
        self.app.settle()   # first what the keys before it moved, as a key's land does
        if not 0 <= row < self.row_count:   # the header past its sorts, its title: all sessions, as Esc
            if "row" in event.style.meta and self.show_cursor:   # not the room below the rows
                event.prevent_default()
                self.app.unfilter()
            return
        if not self.show_cursor:   # none selected: the click selects its row, where DataTable would do nothing
            event.prevent_default()
            self._set_hover_cursor(True)
            with self.prevent(DataTable.RowHighlighted):
                self.move_cursor(row=row, animate=False)
            self._post_selected_message()
        elif event.chain == 1 and row == self.cursor_row:   # the selected one: unselected, as Esc. Not on
            event.prevent_default()   # a double-click's second click, which selects it again
            self.app.unfilter()
        else:
            self.call_next(self._after_click, self.cursor_coordinate)

    def _after_click(self, before) -> None:
        if self.cursor_coordinate.row != before.row:   # the table selects it itself if unmoved
            self._post_selected_message()

    def _post_selected_message(self) -> None:
        # a click's selection, as Enter's (select_now): handled as the app's next callback,
        # which land runs before the next key acts, not posted to reach the app behind them
        self.app.call_next(select_now, self)


class AwayClose(Static):
    """The away card's close control (✕)."""

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.dismiss_away()


class AwayCard(OptionList):
    """What happened while the person was away (away.py, #223), above the inbox: a heading
    per group, then its lines, each picked (Enter or a click) to jump to it as an inbox row
    does. Esc, or the close control above it, dismisses it."""

    BINDINGS = [Binding("enter", "select", "Jump", show=False),
                Binding("escape", "app.dismiss_away", "Dismiss", show=False)]


class SearchGlass(Static):
    """The magnifying glass at the inbox's top right, on its border (#273): a click opens the
    search popover (SearchItems). Its press is its own, never the pane's title drag (Slot)."""

    def on_mount(self) -> None:
        self.tooltip = "Search the inbox (or type while it has focus)"

    def _on_mouse_down(self, event: events.MouseDown) -> None:
        event.stop()

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.action_search()


class InboxPane(Vertical):
    """The inbox's pane, keeping its magnifying glass (SearchGlass) on its top border at the
    right whatever its width."""

    def on_resize(self) -> None:
        for glass in self.query(SearchGlass):
            glass.styles.offset = (max(0, self.size.width - 5), -1)


class ItemList(SinkList):
    """The inbox's items, with a multi-selection to close questions in one go, by row key
    so it survives refreshes. Ctrl+click toggles a row, Shift+click takes the range from the
    last one toggled; Ctrl+Space and Shift+Up/Down do the same from the keyboard, for terminals
    that keep Shift+click for their own text selection. Ctrl+A marks the finished rows."""

    # here only, not the app's: in an answer box Backspace and Delete edit the text (#64). Off
    # the footer, as Alt+S is: ahead of the app's keys it pushed Relaunch all off at 100 columns (#135)
    BINDINGS = [Binding("delete", "app.close_question", "Close", show=False, key_display="Del"),
                Binding("backspace", "app.close_question", "Close", show=False),
                Binding("ctrl+space", "toggle_mark", "Mark", show=False),
                Binding("ctrl+@", "toggle_mark", "Mark", show=False),   # Ctrl+Space, as most terminals send it
                Binding("ctrl+a", "app.mark_finished", "Mark finished", show=False),
                # Windows Terminal sends it as CSI 3;5~, which Textual reads as ctrl+delete
                Binding("ctrl+delete", "app.delete_completed", "Delete completed", show=False, key_display="Ctrl+Del"),
                Binding("alt+p", "app.toggle_pinned", "Pin", show=False),
                Binding("shift+up", "extend(-1)", "Extend up", show=False),
                Binding("shift+down", "extend(1)", "Extend down", show=False)]

    class MarksChanged(Message):
        pass

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.marked: set[str] = set()
        self.anchor: str | None = None
        self.toggles: dict[str, bool] = {}   # each parent row's key: whether its children are hidden

    def _render_line(self, y: int, x1: int, x2: int, base_style: Style) -> Strip:
        """The row's line, and on a parent's its + / - (TOGGLE) in the line's last cell, a
        blank cell before it so it never sits on the title's text, whatever the scroll: a click
        there toggles its children (_on_click)."""
        strip = super()._render_line(y, x1, x2, base_style)
        if not self.toggles:
            return strip
        try:
            row_key, _ = self._get_offsets(y)
        except LookupError:
            return strip
        shut = self.toggles.get(row_key.value)
        width = strip.cell_length
        if shut is None or width < 3:
            return strip
        meta = {"row": self._row_locations.get(row_key), "column": len(self.columns) - 1, "toggle": row_key.value}
        gap = Style.from_meta(meta) + (base_style or Style())
        mark = Strip([Segment(" ", gap), Segment("+" if shut else "-", TOGGLE + Style.from_meta(meta))])
        return Strip.join([strip.crop(0, width - 2), mark])

    def set_marks(self, marks: set[str], anchor: str | None = None) -> None:
        self.marked = {k for k in marks if not k.endswith("|")}   # not the conversation row
        self.anchor = anchor
        self.post_message(self.MarksChanged())

    def toggle(self, key: str) -> None:
        # the first toggle starts from the highlighted row, as file managers do
        marks = set(self.marked) or {self.cursor_key()} - {None, key}
        self.set_marks(marks ^ {key}, key)

    def extend_to(self, key: str) -> None:
        keys = [k for k in self.final() if k]   # the range as it will stand, not a moving frame's
        anchor = self.anchor if self.anchor in keys else self.cursor_key()
        lo, hi = sorted((keys.index(anchor), keys.index(key)))
        self.set_marks(set(keys[lo:hi + 1]), anchor)

    async def _on_click(self, event) -> None:
        if self.swallowed(event):
            return
        meta = event.style.meta
        if "toggle" in meta:   # a parent's + / -: its children shown or hidden, the row not selected
            event.prevent_default()
            event.stop()
            if event.chain == 1:   # a double-click's second click toggles nothing more
                self.app.settle()
                self.app.toggle_children(meta["toggle"])
            return
        self.app.settle()   # first what the keys before it moved: the rows they leave are the ones clicked
        if "row" not in meta or meta["row"] < 0:
            return
        if meta["row"] >= self.row_count:   # the settle refilled the list, shorter: below its rows, as typed slowly
            event.prevent_default()   # not DataTable's, which would clamp the cursor onto the last row
            return
        key = self.keys()[meta["row"]]
        column = meta.get("column", -1)
        if 0 <= column < len(self.ordered_columns) and self.ordered_columns[column].key.value == "pin":
            event.prevent_default()   # its pin toggled, the row not selected
            if event.chain == 1:
                self.app.toggle_pinned(key)
            return
        if not self.show_cursor:   # hidden (a pick in another pane, #148): the click selects its row, opening nothing
            event.prevent_default()
            with self.prevent(DataTable.RowHighlighted):
                self.move_cursor(row=meta["row"], animate=False)
            self.app.pick_item(key)
            return
        if event.ctrl or event.shift or event.meta:   # Alt (meta) for Shift, which Windows Terminal keeps
            event.prevent_default()   # not DataTable's: a click on the highlighted row opens it
            self.toggle(key) if event.ctrl else self.extend_to(key)
            self.move_cursor(row=meta["row"], animate=False)
        elif self.marked or self.anchor:   # a plain click starts afresh
            self.set_marks(set(), key)

    async def action_select_cursor(self) -> None:
        if self.show_cursor:
            await select_now(self)
        elif key := self.cursor_key():   # hidden: Enter brings it back where it was, as a moving key does
            self.app.pick_item(key)

    def go(self, where, page: int = 0) -> None:
        if self.show_cursor:
            super().go(where, page)
        elif key := self.cursor_key():   # hidden (a pick in another pane, #148): back where it was, selected
            self.app.pick_item(key)

    def _post_selected_message(self) -> None:
        # a double-click's selection, which opens the item, as the session list's click
        self.app.call_next(select_now, self)

    def on_key(self, event: events.Key) -> None:
        """A printable key no binding took (every inbox binding has a modifier, #189): the
        search popover opened with it typed (#273). Not Space, which would search for nothing."""
        if event.is_printable and event.character and not event.character.isspace():
            event.stop()
            event.prevent_default()
            self.app.action_search(event.character)

    def action_toggle_mark(self) -> None:
        if self.show_cursor and self.cursor_key():
            self.toggle(self.cursor_key())

    def action_extend(self, step: int) -> None:
        if not self.row_count:
            return
        if self.anchor not in self.keys():
            self.anchor = self.cursor_key()
        self.go(lambda i, n: i + step)
        self.extend_to(self.cursor_key())


class UndoInBounds(TextArea):
    """A TextArea whose undo and redo keep the cursor in the text (#301): every text box.
    Textual sizes the box for an undo or redo before it puts the selection back, so the
    cursor is still where the batch left it: an undone Enter's row, gone. When the box
    shrinks past its scrollbar, the scrollbar's going scrolls to that row and raises
    ValueError. So the cursor goes first to where the batch starts, which every edit in it
    leaves in place; Textual then puts the selection back as before."""

    def undo(self) -> None:
        self.cursor_to_start(self.history.undo_stack)
        super().undo()

    def redo(self) -> None:
        stack = self.history.redo_stack
        # a redone edit that keeps the selection's offset (an emoji swapped in, a suggestion
        # taken) lands the cursor relative to where it is, so it stays; one typed lands it at
        # the edit's end wherever it was
        if stack and not stack[-1][-1].maintain_selection_offset:
            self.cursor_to_start(stack)
        super().redo()

    def cursor_to_start(self, stack: list) -> None:
        if stack:
            self.selection = Span.cursor(min(edit.top for edit in stack[-1]))


class FollowsCursor(UndoInBounds):
    """A TextArea whose scroll follows the cursor down an edit: the answer box (#298) and the
    doc editor (#300)."""

    def edit(self, edit):
        # Textual moves the cursor, and scrolls to it, before it grows the box's virtual size
        # for the edit, so the scroll is clamped to the old height: Enter on the last row
        # visible, or a line wrapping past it, left the new row out of sight (#298). Once
        # the size is right, the same scroll again, for an edit that moved the cursor
        before = self.selection
        result = super().edit(edit)
        if self.selection != before:
            self.scroll_cursor_visible()
        return result


class Compose(FollowsCursor):
    """An answer box. Ctrl+A selects all of it, as in other editors (TextArea's own is line
    start). Ctrl+Enter submits what's typed: queued or sent at once, by the session's mode.
    Most terminals (Windows Terminal among them) send Ctrl+Enter as a line feed, which
    arrives as ctrl+j, so both are bound.
    Emoji: a complete :code: turns into its emoji as it's typed, and a code being typed
    shows suggestions in the hint line: Up and Down choose one (the first to start with),
    Tab or Enter takes it, and a click takes the one clicked (#201)."""
    BINDINGS = [Binding("ctrl+enter", "app.submit", "Submit", show=False),   # the app's shows in the footer
                Binding("ctrl+j", "app.submit", "Submit", show=False),
                Binding("ctrl+a", "select_all", "Select all", show=False),   # not line start
                # the conversation (or thread) above: focus stays here (#77), so its page keys do
                Binding("pageup", "page(-1)", "Page up", show=False),
                Binding("pagedown", "page(1)", "Page down", show=False),
                # another emoji suggestion while a code is typed, else another line (#201)
                Binding("up", "choose(-1)", "Up", show=False),
                Binding("down", "choose(1)", "Down", show=False)]

    def action_choose(self, step: int) -> None:
        if found := self.suggestions()[1]:
            self.chosen = (self.chosen + step) % len(found)
            self.show_suggestions()
        else:
            self.action_cursor_down() if step > 0 else self.action_cursor_up()

    def action_page(self, step: int) -> None:
        scroll = next(iter(self.screen.query("#detail-scroll, #thread-scroll")), None)
        if scroll is not None:
            scroll.action_page_down() if step > 0 else scroll.action_page_up()

    def _before_cursor(self) -> tuple[int, int, str]:
        row, col = self.cursor_location
        return row, col, self.document.get_line(row)[:col]

    chosen = 0   # the suggestion Tab or Enter takes, by its place (Up and Down move it)
    # where the text typed last left the cursor: a code's suggestions show, and Up and Down
    # choose among them, only while it stays there, not once moved off (nor back onto a code)
    typed_at: tuple[int, int] | None = None

    def suggestions(self) -> tuple[str | None, list[tuple[str, str]]]:
        if self.cursor_location != self.typed_at:
            return None, []
        code = emoji.partial(self._before_cursor()[2])
        return code, emoji.suggest(code) if code else []

    def on_text_area_changed(self, event) -> None:
        row, col, before = self._before_cursor()
        done = re.search(r":([a-z0-9_+\-]+):$", before)
        if done and done.group(1) in emoji.EMOJI:   # a code just closed: swap it in place
            self.replace(emoji.EMOJI[done.group(1)], (row, col - len(done.group(0))), (row, col))
            return
        self.typed_at, self.chosen = (row, col), 0
        self.show_suggestions()

    def on_text_area_selection_changed(self, event) -> None:
        # judged once the edit that moved it, if any, has landed: a key typed moves the cursor
        # (posted before Changed, which moves typed_at too), and the hint mustn't flicker back
        self.call_later(self.moved_off)

    def moved_off(self) -> None:
        if self.typed_at is not None and self.cursor_location != self.typed_at:   # moved off: the hint's back
            self.typed_at = None
            self.show_suggestions()

    def show_suggestions(self) -> None:
        """The suggestions for a code being typed in the hint line, the one chosen marked."""
        hint = next(iter(self.parent.query(Hint)), None)
        if hint is not None:
            hint.suggest(self, self.suggestions()[1], self.chosen)

    def take_suggestion(self, at: int | None = None) -> bool:
        """A suggestion for a code being typed, if there is one, in its place: the one at
        `at` (a click), else the one chosen. Focus here, the cursor after it."""
        code, found = self.suggestions()
        at = self.chosen if at is None else at
        if not 0 <= at < len(found):
            return False
        row, col, _ = self._before_cursor()
        self.replace(found[at][1], (row, col - len(code) - 1), (row, col))
        self.focus()
        return True

    async def _on_key(self, event) -> None:
        # Enter here; Tab is a binding, which acts before the box sees its key (take_key),
        # so cycle_focus takes the suggestion there
        if event.key == "enter" and self.take_suggestion():
            event.prevent_default()
            event.stop()


HANDOVER = "Handover to Claude Code in a shell"   # the session menu's entry, no button or key (#257)
# the current session's lifecycle buttons, (caption, id), under the session list: each
# shown only where it applies (#62), and with none selected all but Model shown disabled (D20)
LIFECYCLE = (("Rename", "rename"), ("Relaunch", "relaunch"), ("Park", "park"), ("Forget", "end"), ("Model", "model"),
             ("Fork", "fork"))
# a session's conversation buttons, (caption, id, variant): under those, for the current
# session, highlighted there (D20; none while unfiltered); in a full-screen item's bar, for its session
CONVERSATION = (("Mode", "mode", "default"), ("Send", "send", "primary"), ("Interrupt", "interrupt", "error"),
                ("Compact", "compact", "default"), ("Shell", "shell", "default"))


# each root's buttons by id, as show_button found them: they live as long as it does, and
# finding them again each second was a good part of the refresh
HELD_BUTTONS: weakref.WeakKeyDictionary[Widget, dict[str, Button]] = weakref.WeakKeyDictionary()


WIDE_CAPTION = 12   # cells a lifecycle button's caption has in the session pane's three-column grid


def show_button(root: Widget, button_id: str, label: str, disabled: bool | str, shown: bool = True) -> None:
    """A button's caption and state (look), wherever it lives under root."""
    held = HELD_BUTTONS.setdefault(root, {})
    button = held.get(button_id)
    if button is None:
        button = next(iter(root.query(f"#{button_id}")), None)
        if button is None:   # the app's first refresh can come before the buttons mount
            return
        held[button_id] = button
    look(button, label, disabled)
    button.display = shown


BUSY = "busy"   # a button's state (look) while its action is under way (#404): neither on nor off
# the busy mark: a step each time the button is shown, so each refresh (the 1 s tick), no timer of its own
BUSY_MARKS = "⠋⠙⠸⠴⠦⠇"
BUSY_TIP = "Still under way: it comes back once that lands"


def look(button: Button, label: str, state: bool | str) -> None:
    """A button's caption and state: off (True, it doesn't apply: dark grey), busy (BUSY, its
    action under way, #404: on, its caption dimmed with a mark beside it that moves, and its
    tooltip and a press, a click or a key, saying it's still under way: BusyButton), or on (False)."""
    busy = state == BUSY
    if busy != button.has_class("busy"):
        button.set_class(busy, "busy")
        if busy:
            button.idle_tip, button.tooltip = button.tooltip, BUSY_TIP
        else:
            button.tooltip = getattr(button, "idle_tip", button.tooltip)
    button.caption = label
    shown = f"{label} {BUSY_MARKS[int(time.monotonic()) % len(BUSY_MARKS)]}" if busy else label
    if str(button.label) != shown:
        button.label = shown
        # a caption past a grid cell's room (Stop & Forget) spans two, as Mode does; the mark never counts
        button.set_class(len(label) > WIDE_CAPTION, "wide")
    button.disabled = state is True


def busied(busy: bool) -> bool | str:
    """A busy button's state for look: BUSY while its action is under way, else on."""
    return BUSY if busy else False


def usable(button: Button) -> bool:
    """Whether a button shows and can act now: neither off nor busy (look)."""
    return button.display and not button.disabled and not button.has_class("busy")


BUSY_FOR = 30   # seconds a pressed button stays off for want of word from its session (#107)
# the buttons that stay off while what they started is under way (busy_buttons): a session's
# lifecycle and conversation buttons, and Compact on the question suggesting it
BUSY_BUTTONS = ("relaunch", "park", "end", "model", "fork", "interrupt", "compact", "handover", "compact-now")
OUTLIVE = ("relaunch", "fork")   # pressed whether or not the session runs: its death doesn't end them


@dataclasses.dataclass
class Press:
    """A busy button's action, from its press (or from the store showing it under way, by
    another app or before this one started: pressed False) until it lands. since: when, on
    Press.now; at: the store's stamp then, against the session's own stamps; seen: the store
    has shown it under way; ref: the question a Compact from it answers; expired: BUSY_FOR
    passed with no word, the button on again."""
    since: float
    at: str
    pressed: bool = True
    seen: bool = False
    ref: str | None = None
    expired: bool = False
    now = staticmethod(time.monotonic)   # a test runs it on its own clock


def asked_ago(s, button: str) -> float:
    """How long ago, in seconds, the store says a Park or Forget was asked (its UTC
    *_requested_at), so one followed after a restart has its BUSY_FOR counted from then,
    not from now. 0 for any other button, or a stamp that doesn't read."""
    at = models.field(s, f"{button}_requested_at") if button in ("park", "end") else None
    try:
        return max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds()) if at else 0.0
    except (TypeError, ValueError):
        return 0.0


def under_way(button: str, s, status: str, relaunching: bool) -> bool:
    """Whether a session's row shows a busy button's action under way, before it lands: a
    host command not yet taken, a compaction or a shell hand-over going on, a model not yet
    applied, a Park or Forget request not yet acted on, a Relaunch not yet back. Fork and the
    question's Compact have no column: their word is a notice, or the question closing."""
    command, activity = models.field(s, "host_command"), models.field(s, "activity") or ""
    if button == "compact":
        return command == "compact" or compacting_now(s)
    if button == "interrupt":
        return command == button
    if button == "handover":   # the hub's verb and the store's column keep the name shell (#257)
        return command == "shell" or activity == SHELL_OPENING and not models.field(s, "shell")
    if button == "model":
        want, got = models.field(s, "model"), models.field(s, "applied_model")
        return bool(want and got and want != got)   # none applied yet: a host that never will (on relaunch)
    if button in ("park", "end"):
        return bool(models.field(s, f"{button}_requested_at"))
    if button == "relaunch":
        return relaunching or status == "starting"
    return False


class CompactorOverlay(Widget, can_focus=False):
    """A compaction's art over the middle of the conversation (#324), from the hub's dock entry
    (compactor.dock_text): big and moving where the conversation is wide enough for the 60 by
    12 frame (big), the scene's small still below that or with the app's animation off the big
    still, and the cycle's newest crew excerpt under it. Absolute, so it takes no height from
    the conversation, which scrolls and follows under it as ever (a wheel over it scrolls it).
    Esc or a click (its ✕ at the top right, #349, or anywhere on it) hides it for the rest of
    its cycle (dismiss); an end's final frame stays
    compactor.LINGER seconds, then it goes the same way. Its own timer, at DOCK_FPS (or the
    app's rate if lower), runs only while it shows, and draws only this widget (#287, #268)."""
    DEFAULT_CSS = """
    CompactorOverlay { position: absolute; overlay: screen; display: none; height: auto; padding: 0 1;
                       border: round #2f8cff; background: #0a0a1a;
                       border-title-align: right; border-title-color: #c8d0e0; }
    """
    CLOSE = "✕"   # its border title, top right (#349): a click on it, as anywhere, dismisses
    timer = None
    linger = None   # an end's one-shot: the final frame's LINGER seconds out
    shown: "compactor.Docked | None" = None
    drawn = None   # what the last frame drew (paint): the same again draws nothing
    drawn_at = -1.0   # when its timer last drew, by WheelhouseApp.wall (frame_due)
    fps = 0.0   # its rate, read as it opens (show)
    under: Widget | None = None   # the conversation it's centred on (WheelhouseApp.on_mount)

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.dismissed: set[str] = set()   # cycles hidden for the rest of their run, by id
        self.border_title = self.CLOSE

    @staticmethod
    def now() -> float:
        """The animation's clock, epoch seconds as a stage's start is (a test runs it on its own)."""
        return time.time()

    def big(self) -> bool:
        """Whether the conversation has room for the big frame, border and padding with it."""
        return self.under is not None and self.under.size.width >= compactor.BIG_WIDTH + 4 \
            and self.under.size.height >= compactor.BIG_HEIGHT + 2

    def show(self, text: str | None) -> None:
        """Show a dock entry (compactor.dock_text), or with None (or its cycle dismissed) close."""
        shown = None if text is None else compactor.docked(text)
        if shown is None or shown.cycle in self.dismissed:
            self.close()
            return
        if shown != self.shown:
            self.shown, self.drawn, self.display = shown, None, True
            self.ends()
            if self.shown is None:   # its linger already out
                return
            self.paint()
        if self.timer is None:   # the rate read as it opens, never at each frame (it reads the .env files)
            self.fps = min(DOCK_FPS, features.animation_fps())
        if self.fps and self.timer is None:
            self.timer = self.set_interval(1 / self.fps, self.frame_due)

    def ends(self) -> None:
        """An end's final frame: dismissed LINGER seconds after that stage began."""
        if self.linger is not None:
            self.linger.stop()
            self.linger = None
        if self.shown.state in compactor.ENDS:
            left = self.shown.since + compactor.LINGER - self.now()
            if left <= 0:
                self.dismiss()
            else:
                self.linger = self.set_timer(left, self.dismiss)

    def close(self) -> None:
        """Hidden, its timers stopped."""
        for t in (self.timer, self.linger):
            if t is not None:
                t.stop()
        self.timer = self.linger = self.shown = self.drawn = None
        self.display = False

    def dismiss(self) -> bool:
        """Hidden for the rest of its cycle (Esc, a click, its linger out): whether it showed."""
        if self.shown is None:
            return False
        self.dismissed.add(self.shown.cycle)
        self.close()
        return True

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.dismiss()

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if self.under is not None:   # the conversation under it scrolls, as with nothing on top
            event.stop()
            self.under._forward_event(event)

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if self.under is not None:
            event.stop()
            self.under._forward_event(event)

    def frame(self) -> tuple:
        """What this moment draws: the stage, big or not, and its frame number (compactor.TICKS)."""
        big = self.big()
        moving = big and self.fps > 0
        return self.shown.state, big, int(max(0.0, self.now() - self.shown.since) * compactor.TICKS) if moving else -1

    def frame_due(self) -> None:
        """Its timer: a frame (paint), unless the app's animation rests (WheelhouseApp.resting,
        #385); the preview's app (preview.py) never does."""
        resting = getattr(self.app, "resting", None)
        at = self.app.wall() if resting else 0.0
        if resting is None or not resting(at, self.drawn_at):
            self.drawn_at = at
            self.paint()

    def paint(self) -> None:
        """The frame for now, drawn only if it differs from the last."""
        if self.shown is None:
            return
        frame = self.frame()
        if frame != self.drawn:   # a new size (big or not) lays it out again
            resized = self.drawn is None or frame[:2] != self.drawn[:2]
            self.drawn = frame
            if resized:
                self.place()
            self.refresh(layout=resized)

    def place(self) -> None:
        """Its width (the frame's, border and padding with it, no wider than the conversation),
        centred on the conversation (under), in its parent's coordinates."""
        if self.under is None or self.parent is None or not self.display:
            return
        box, pane = self.under.region, self.parent.content_region
        width = min((compactor.BIG_WIDTH if self.big() else compactor.WIDTH) + 4, box.width)   # cut, never off the pane
        if self.styles.width is None or self.styles.width.value != width:
            self.styles.width = width
        if self.styles.max_height is None or self.styles.max_height.value != box.height:
            self.styles.max_height = box.height   # never over the answer box: cut, the crew's line dropped first (render)
        offset = (max(0, box.x - pane.x + (box.width - width) // 2),
                  max(0, box.y - pane.y + (box.height - self.outer_size.height) // 2))
        if tuple(int(v.value) for v in self.styles.offset) != offset:
            self.styles.offset = offset

    def render(self) -> RenderableType:
        if self.shown is None or self.drawn is None:
            return Text()
        state, big, f = self.drawn
        scene = self.shown.scene
        art = art_text(*scene.frame(state, max(f, 0) / compactor.TICKS, animate=f >= 0)) if big \
            else Text(scene.walls[state], style=VOICE["stage"], no_wrap=True, overflow="ellipsis")
        crew = Text("\n".join(self.shown.excerpt), style=VOICE["crew"])
        room = (self.under.size.height if self.under is not None else 0) - 2 - len(art.split()) - 1
        if not self.shown.excerpt or len(crew.wrap(self.app.console, max(self.content_size.width, 1))) > room:
            return art   # the crew's line only where it fits under the art in the conversation's height
        return Group(art, Text(""), crew)

    def on_resize(self) -> None:
        self.place()


class ConversationScroll(VerticalScroll, can_focus=False):
    """The conversation pane's scroll, or a full-screen item's thread's, never a Tab stop: a
    click in it puts focus in the answer box (#77), where PgUp and PgDn scroll it; on a doc,
    which has no box, in the doc, whose keys scroll it. At its end (within a line), it stays
    there when its view changes size (#200): shorter (emoji suggestions wrapping under the box,
    the box's splitter, a button row shown) or narrower, its text wrapping taller. Left to
    itself the last lines go under, and once more than a line is hidden, what's new no longer
    follows (paint_detail's test)."""
    _seen_size: tuple[int, int] | None = None   # the view's size as last laid out
    at_end = False   # at its end (within a line), as last laid out or scrolled; not once it shows something else
    overlay: "CompactorOverlay | None" = None   # centred on it, so placed again as it resizes (#324)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        was, self.at_end = self.at_end, new_value >= self.max_scroll_y - 1
        if new_value <= 0 < old_value:
            self.at_top()
        elif self.at_end and not was and self.id == "detail-scroll" and hasattr(self.app, "reached_end"):
            self.app.reached_end()

    def on_mouse_scroll_up(self) -> None:
        if self.scroll_y <= 0:   # at its top already, scrolled again: asked again
            self.at_top()

    def at_top(self) -> None:
        """Scrolled to its top: a conversation with more before it reads a page more (#347)."""
        if self.id == "detail-scroll" and hasattr(self.app, "reached_top"):
            self.app.reached_top()

    def on_resize(self) -> None:
        before, self._seen_size = self._seen_size, tuple(self.container_size)
        if self.at_end and before is not None and self._seen_size != before:   # its own size, not only its content's
            self.scroll_end(animate=False, immediate=True)
        self.at_end = self.scroll_y >= self.max_scroll_y - 1
        if self.overlay is not None:   # big or not by its width, and centred again
            self.overlay.paint()
            self.overlay.place()

    def on_mouse_down(self) -> None:
        self.app.focus_answer()


class BusyButton(Button):
    """A button that can look busy (look, #404): pressed then, by a click, Enter or its key
    (action_press), it says its action is still under way and does nothing more."""

    def press(self) -> Self:
        if self.has_class("busy"):
            self.say_busy()
            return self
        return super().press()

    def say_busy(self) -> None:
        self.app.notify(f"{getattr(self, 'caption', self.label)}: still under way", severity="warning")


class BarButton(BusyButton):
    """A button of the inbox or a full-screen item, the panes' and the bars': a Tab stop
    (tab_stops) that a click doesn't focus, so a click leaves the answer box, and what's
    typed, where it was (#77)."""
    FOCUS_ON_CLICK = False


# the stops before the buttons (tab_stops): the inbox's lists, then a module's (TAB_LIST: the
# Decisions pane's), then whichever answer box shows (Deny's reason in its place, or a doc shown
# in the detail pane, which has no box: focusable only then, so its keys scroll it); a
# full-screen item's box. Any other pane is no stop
TAB_ORDER = ("session-list", "away", "items", "answer", "detail", "detail-editor", "thread-answer", "docview", "docview-editor",
             "docview-answer", "deny-reason")
INPUT_KEPT = 60   # seconds between writes of the last input (away.LAST_INPUT), as the app closes besides
LISTS_AFTER = "items"   # where a module's lists (TAB_LIST) come in TAB_ORDER: after it
ANSWER_BOXES = TAB_ORDER[TAB_ORDER.index("answer"):]


def reading_order(button: Button) -> tuple:
    """Where a button comes in reading order: each pane's from the left, top to bottom, then
    the send bar's."""
    pane = next((a for a in button.ancestors if isinstance(a, SendBar) or a.has_class("panel")), button.screen)
    return isinstance(pane, SendBar), pane.region.x, button.region.y, button.region.x


def tab_stops(screen: Screen) -> list[tuple[Widget, str | None]]:
    """Tab's stops on the inbox and a full-screen item (#77), the one place they are said:
    TAB_ORDER's that show, a module's lists (TAB_LIST) after the inbox's, then a tour
    callout's Next, then every BarButton shown and enabled in reading order, then a pane that
    says its own (tab_parts: the stats pane's effort slider and zoom), each as (widget, part).
    Nothing else is one, whatever else can take focus (a click on it, or a key)."""
    chain = screen.focus_chain
    lists = [w for w in chain if getattr(w, "TAB_LIST", False)]
    return [(w, None) for w in [w for id_ in TAB_ORDER for w in [*(v for v in chain if v.id == id_),
                                                                  *(lists if id_ == LISTS_AFTER else ())]]
            + [w for w in chain if w.id == "tour-next"]
            + sorted((w for w in chain if isinstance(w, BarButton)), key=reading_order)] + \
        [(w, part) for w in chain if hasattr(w, "tab_parts") for part in w.tab_parts()]


def stop_of(widget: Widget | None) -> tuple[Widget | None, str | None]:
    """The stop (tab_stops) a focused widget is at."""
    return widget, getattr(widget, "at", None) if hasattr(widget, "tab_parts") else None


class Columns(Horizontal):
    """The three columns. Every pane sits in them, so their resize, the terminal's (or the
    first layout), is when the splitters' sizes are fitted to the room again."""

    def on_resize(self) -> None:
        self.app.call_after_refresh(self.app.fit_layout)


class Slot(Vertical):
    """One of the seven places a pane goes (slot()). A pane's title, its top border row, is its
    drag handle (D116, .plan/modules.md): pressed (the pointer captured, as a splitter does) and dragged, the pane under the pointer
    lights up teal as the target, and the release swaps the two panes' slots
    (WheelhouseApp.swap). Esc during the drag (take_key), or a release on its own slot or
    outside the grid, changes nothing; so does a plain click, as a drag starts only once the
    pointer leaves the cell pressed. In the style of a row's drag (T114)."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.press: Offset | None = None   # where a title was pressed
        self.dragging = False
        self.target: "Slot | None" = None   # the slot the release would swap with, lit

    def titled(self, at: Offset) -> bool:
        """Whether `at` (screen) is on the title row of a pane here."""
        return any(w.display and w.region.y == at.y and w.region.x <= at.x < w.region.right for w in self.children)

    def _on_mouse_down(self, event: events.MouseDown) -> None:
        self.press = None
        if event.button != 1 or event.ctrl or event.shift or event.meta or not self.titled(event.screen_offset):
            return
        self.press = event.screen_offset
        self.capture_mouse()   # the pointer's moves are this slot's wherever it goes, as a splitter's are

    def _on_mouse_move(self, event: events.MouseMove) -> None:
        if self.press is None:
            return
        if not event.button:   # the release never arrived (outside the terminal, say): nothing moves
            self.end_drag(drop=False)
            return
        if not self.dragging:
            if event.screen_offset == self.press:   # not yet off the cell pressed: still a click
                return
            self.dragging = True
            self.screen.clear_selection()   # the press began a text selection too: the drag's, not one
        event.stop()
        self.aim(self.app.slot_at(event.screen_offset))

    def _on_mouse_up(self, event: events.MouseUp) -> None:
        if self.dragging:
            event.stop()
            self.end_drag(drop=True)
        elif self.press is not None:   # a plain click: nothing
            self.end_drag(drop=False)

    def aim(self, at: "Slot | None") -> None:
        at = None if at is self or (at is not None and not at.display) else at
        if at is not self.target:
            if self.target is not None:
                self.target.remove_class("-swap-target")
            if at is not None:
                at.add_class("-swap-target")
            self.target = at

    def end_drag(self, drop: bool) -> None:
        target = self.target
        self.aim(None)
        self.press, self.dragging = None, False
        self.release_mouse()
        self.screen.clear_selection()
        if drop and target is not None:
            self.app.swap(self, target)


class SendBar(Horizontal):
    """Always on screen above the footer: Send all, every session's queue, and a line
    saying what the session in context is doing. Send all's key is Alt+Shift+A (BUTTON_KEYS):
    Windows Terminal sends Ctrl+Shift+S and Ctrl+Alt+S as plain Ctrl+S. A click on a button
    never takes focus, so it leaves the answer box (and what's typed in it) where it was.

    On the inbox the session's own buttons (CONVERSATION) sit under the session list. A
    full-screen item has no session list, so its bar carries them too (conversation=True),
    for the item's session: Mode, Send, and for a session run by a wheelhouse host what its
    terminal would have given, Interrupt and Compact (Handover, in its menu, gives the real
    Claude Code in a tab); and Shell, a quick shell, for any (#257). Allow, Always and Deny sit with the permission item (PermissionButtons)."""
    DEFAULT_CSS = """
    SendBar { height: 1; background: #12122a; }
    SendBar Button { min-width: 12; margin: 0 1 0 0; padding: 0 1; }
    SendBar #activity { width: 1fr; height: 1; color: #05d9e8; text-style: italic; padding: 0 1; }
    """

    def __init__(self, conversation: bool = False, **kwargs):
        super().__init__(**kwargs)
        self.conversation = conversation

    def compose(self) -> ComposeResult:
        # compact: a variant's own border (tall, top and bottom) outranks the bar's
        # "border: none", and made each button two rows high in a one-row bar, its caption
        # on the row the footer covers
        buttons = CONVERSATION if self.conversation else ()
        for label, id_, variant in (*buttons[:2], ("Send all", "send-all", "warning"), *buttons[2:]):
            yield BarButton(label, variant, id=id_, compact=True, tooltip=BUTTONS[id_])
        yield Label("", id="activity")

    def activity(self, text: str) -> None:
        label = getattr(self, "activity_label", None) or next(iter(self.query("#activity")), None)
        self.activity_label = label   # held once found: it lives as long as the bar
        if label is not None and str(label.content) != text:
            label.update(Text(text))   # plain: the session's own words, never markup


class PermissionButtons(Horizontal):
    """In place of the answer box while the item in context is an open permission (P) item:
    the answer is a button, applied at once whatever the session's send mode (#53), and the
    box doesn't show. Deny first takes an optional reason (DenyReason), in place of these. Only a host's session posts permission items. EXPERIMENTAL (features.py): SDK mode is not for
    use by anyone other than the author until Anthropic's terms are confirmed."""
    DEFAULT_CSS = """
    PermissionButtons { height: 1; display: none; background: #12122a; }
    PermissionButtons Button { min-width: 12; margin: 0 1 0 0; padding: 0 1; }
    """

    def compose(self) -> ComposeResult:
        for label, id_, variant in (("Allow", "allow", "success"), ("Always", "always", "primary"),
                                    ("Deny", "deny", "error")):
            # compact: one row, as in the send bar
            yield BarButton(label, variant, id=id_, compact=True, tooltip=BUTTONS[id_])


DENY_CAPTION = ("Why deny? (optional) The session reads this as your reason, so it can try something else. "
                "Enter denies, Esc goes back.")


class DenyReason(Vertical):
    """In place of the permission buttons once Deny is pressed: an optional reason, which the
    session reads as the denial (host.py), so it can try something else. Enter denies with it
    (none: a plain deny), Esc gives the buttons back with nothing sent. target: the item it
    denies while it shows; the item in context changing, or answered elsewhere, takes it away."""
    DEFAULT_CSS = """
    DenyReason { height: auto; display: none; background: #12122a; }
    DenyReason Label { width: 1fr; color: #05d9e8; padding: 0 1; }
    """
    BINDINGS = [Binding("escape", "back", show=False)]   # before a full-screen item's Esc

    target: tuple[str, str] | None = None

    def compose(self) -> ComposeResult:
        yield Label(DENY_CAPTION)
        yield Input(id="deny-reason", compact=True)

    def action_back(self) -> None:
        self.target = None
        self.app.paint_sendbar()


# what follows a Compact the wheelhouse asks for (store.THEN), as its question and dialog offer it
THEN_CHOICES = (("compact", "Just compact"), ("send", "Then send the queued answers"), ("park", "Then park it"))


def then_choice(radios: "RadioSet") -> str:
    """The THEN a set of THEN_CHOICES' radio buttons has pressed: its ids end with it."""
    pressed = radios.pressed_button
    return pressed.id.rsplit("-", 1)[1] if pressed is not None and pressed.id else DEFAULT_THEN


def then_radios(id_: str) -> "RadioSet":
    """THEN_CHOICES as radio buttons, DEFAULT_THEN pressed."""
    return RadioSet(*[RadioButton(label, value=then == DEFAULT_THEN, id=f"{id_}-{then}") for then, label in THEN_CHOICES],
                    id=id_)


class CompactButtons(Horizontal):
    """Over the answer box while the item in context is the host's open question suggesting
    Compact (host.nudge): Compact and Leave it, and what follows the compaction (THEN_CHOICES).
    Text typed in the box below is optional: the compaction's instructions, used instead of
    asking the session what to keep; Ctrl+Enter compacts with it too. Only a host's session
    is asked. EXPERIMENTAL (features.py), as PermissionButtons."""
    DEFAULT_CSS = """
    CompactButtons { height: 1; display: none; background: #12122a; }
    CompactButtons Button { min-width: 12; margin: 0 1 0 0; padding: 0 1; }
    CompactButtons RadioSet { layout: horizontal; width: auto; height: 1; border: none; padding: 0;
                              background: #12122a; }
    CompactButtons RadioButton { height: 1; padding: 0 1 0 0; background: #12122a; }
    """

    def compose(self) -> ComposeResult:
        yield BarButton("Compact", "success", id="compact-now", compact=True, tooltip=BUTTONS["compact-now"])
        yield BarButton("Leave it", id="leave-it", compact=True, tooltip=BUTTONS["leave-it"])
        radios = then_radios("compact-then")
        radios.can_focus = False   # no Tab stop (tab_stops), and a click leaves the answer box where it was: 3 to 5 press them
        yield radios
        # on the host's question when a compaction's notes run long (#244), instead of the above
        yield BarButton("Keep waiting", "success", id="keep-waiting", compact=True, tooltip=BUTTONS["keep-waiting"])
        yield BarButton("Abort", "error", id="abort-compaction", compact=True, tooltip=BUTTONS["abort-compaction"])

    def waiting(self, on: bool) -> None:
        """The notes question's buttons (on), or the question suggesting Compact's."""
        for w in self.children:
            shown = on == (w.id in ("keep-waiting", "abort-compaction"))
            if w.display != shown:
                w.display = shown

    @property
    def then(self) -> str:
        return then_choice(self.query_one(RadioSet))


class RunButtons(Horizontal):
    """Over the answer box while the item in context is a command item still to run (#257), or
    running, Run disabled till its run fails (#339): Run, which opens the command in RunCommand. A real button, never a segment of the item's text,
    so no session text reaches markup."""
    DEFAULT_CSS = """
    RunButtons { height: 1; display: none; background: #12122a; }
    RunButtons Button { min-width: 12; margin: 0 1 0 0; padding: 0 1; }
    """

    def compose(self) -> ComposeResult:
        yield BarButton("Run", "success", id="run-command", compact=True, tooltip=BUTTONS["run-command"])


class SteadyFooter(Footer):
    """Textual's Footer, rebuilt only when the keys it shows change: Textual rebuilds it on every
    focus move, which a busy machine feels as lag moving to the answer box (#366)."""
    shown: tuple | None = None   # the keys of its last build: None before the first

    def keys_shown(self) -> tuple:
        """What a build would show: each shown binding's key, label, action, state and tip."""
        active = self.screen.active_bindings
        palette = active.get(self.app.COMMAND_PALETTE_BINDING) if self.show_command_palette else None
        return tuple((b.key, self.app.get_key_display(b), b.description, b.action, b.group, enabled, tip)
                     for _, b, enabled, tip in active.values() if b.show) + (palette and palette[1:],)

    def compose(self) -> ComposeResult:
        self.shown = self.keys_shown() if self._bindings_ready else None
        yield from super().compose()

    def bindings_changed(self, screen: Screen) -> None:
        if self.shown is not None and self.is_attached and screen is self.screen and self.keys_shown() == self.shown:
            return
        super().bindings_changed(screen)


class Beneath:
    """A screen that a dialog can cover. Textual, passing a change on a screen beneath to the
    screen over it, then marks the one beneath for a repaint of its own (Screen._compositor_refresh),
    which it passes up as a change to all of it at the next: so after any change beneath, a dialog
    shaded every line again on every frame of the animation, not the lines that changed (#385).
    That mark is undone here: a screen repaints whole anyway as it comes back on top
    (_on_screen_resume). Textual internals: see the pin in pyproject.toml.

    The lines a change touches are dropped from those a dialog kept of it (Dialog.kept),
    so a dialog's first frame never shows what has changed since: each region marked changed,
    but for a repaint of the whole screen (as it comes back on top, say), which changes
    nothing by itself, the widgets changed since the last frame."""
    updated: set | None = None   # the widgets changed since the last frame (_on_update)

    def _on_update(self, message) -> None:   # before Screen's own (Textual calls each class's in turn)
        if self.updated is None:
            self.updated = set()
        self.updated.add(message.widget)
        self.hidden_change()

    def _on_layout(self, message) -> None:   # before Screen's own, as _on_update
        self.hidden_change()

    def hidden_change(self) -> None:
        """A change while out of sight (under a screen that hides it all, ThreadView say):
        no dialog sees it to keep, and its repaint on top again says nothing of where it was,
        so none of its kept lines are kept (Dialog.kept)."""
        if self is not self.app.screen and self not in self.app._background_screens:
            Dialog.kept.pop(self, None)

    def _compositor_refresh(self) -> None:
        under, marked = self is not self.app.screen, self._repaint_required
        updated, self.updated = self.updated or (), None
        if kept := Dialog.kept.get(self):   # beneath too: a dialog over it keeps them again as it draws them
            regions = set(self._compositor._dirty_regions)
            if self in self._dirty_widgets:   # a repaint of it all
                regions.discard(self.size.region)
                regions |= {widget.region for widget in updated if widget is not self and widget.is_attached}
            for region in regions:
                for y in region.line_range:
                    kept.pop(y, None)
        super()._compositor_refresh()
        if under and not marked:
            self._repaint_required = False


class MainScreen(Beneath, Screen):
    """The app's own screen, under every other (WheelhouseApp.get_default_screen)."""


class ThreadView(Beneath, Screen):
    """One item full screen: its detail, the whole conversation and a compose box. The app's
    refresh tick repaints it, so a reply shows up while it's open; typed text is untouched."""
    BINDINGS = [Binding("escape", "leave", "Back", key_display="Esc")]
    # none of Textual's: on_mount puts focus in the box. Its auto-focus took the first focusable
    # widget, a hidden Allow, and that blur, landing behind a raw burst's Tab, sent focus back
    # to the box from the stop Tab reached (on_descendant_blur)
    AUTO_FOCUS = ""

    def __init__(self, sid: str, ref: str):
        super().__init__()
        self.sid, self.ref = sid, ref
        self.text = None

    def compose(self) -> ComposeResult:
        with ConversationScroll(id="thread-scroll", classes="panel"):
            yield Transcript(id="thread")
        yield PermissionButtons()
        yield DenyReason()
        yield CompactButtons()
        yield RunButtons()
        yield Compose(id="thread-answer")
        yield Hint(classes="answer-hint")
        yield SendBar(conversation=True)
        yield SteadyFooter()

    def on_mount(self) -> None:
        self.box = self.query_one(Compose)
        app, me = self.app, (self.sid, self.ref)
        app.keep_unsent(app.answer, app.box_target, None)   # the inbox box's text, this item's included
        app.box_target = None
        app.keep_unsent(self.box, None, me)
        self.paint()
        app.paint_sendbar()   # its hint and bar now, not at the next refresh
        # at once, not after a refresh as focus() does: keys behind Enter go there. Not on a
        # permission, which shows no box (paint_sendbar gives it back once answered)
        self.set_focus(self.box if self.box.display else None)

    def action_leave(self) -> None:
        if self.app.deny_back():
            return
        self.app.keep_unsent(self.box, (self.sid, self.ref), None)
        self.app.pop_screen()
        # the inbox box takes back its target's text, the bar its session: now, not after a
        # refresh, where text typed into the box behind Esc would be swapped out (take_key)
        self.app.retarget()

    def paint(self) -> None:
        s = self.app.client.session(self.sid)
        blocks, _ = self.app.item_blocks(self.sid, self.ref, s and (s["name"] or short(self.sid)))
        text = "\n\n".join(md for _, md in blocks)
        if text != self.text:
            scroll = self.query_one("#thread-scroll")
            following = scroll.scroll_y >= scroll.max_scroll_y - 1
            self.text = text
            self.query_one("#thread", Transcript).update(render(blocks))
            if following:   # at the newest reply, or opening: scrolled up to read, it keeps its place
                # after a refresh, as the detail pane's: scroll_end's own wait can end before the
                # new reply is laid out, rows short of the end, which stops it following
                self.call_after_refresh(scroll.scroll_end, animate=False)


def doc_blocks(item, doc) -> list[tuple[str, str]]:
    """A doc as blocks, as an item's thread is shown (render): its ref, title, status and
    path, a clear line if its file can't be read, then the file's markdown, rendered by Rich
    as one block (a widget per block made a long one slow to show, and every layout after)."""
    if item is None:
        return [("note", "_gone_")]
    path = doc["path"] if doc else item["body"]
    out = [("head", f"## {item['ref']} · {item['title']}\n\n`doc` · **{item['status']}** · `{path}`")]
    if doc and doc["gone"]:
        out.append(("warn", f"The file {'has gone' if doc['gone'] == 'gone' else 'is not a regular file'}: "
                            + ("this is the last text read." if doc["text"] else "nothing was read.")))
    if doc and doc["text"]:
        out.append(("doc", doc["text"]))
    return out


def doc_path(item, doc) -> str | None:
    """A doc item's file, as doc_blocks shows it (the document's path, else the item's body),
    resolved: what its kept edits go by, so one file has one buffer, however it's reached."""
    path = doc["path"] if doc else item["body"] if item else None
    return os.path.realpath(path) if path else None


def file_blocks(path: str, title: str, doc) -> list[tuple[str, str]]:
    """A module's doc (show_doc) as blocks, as doc_blocks shows an item's: its title and path,
    a clear line if it can't be read or isn't under a doc root, then the file's markdown."""
    out = [("head", f"## {title}\n\n`{path}`")]
    if doc is None:
        out.append(("warn", "The file couldn't be read."))
    elif doc.get("refused"):
        out.append(("warn", f"Not shown: {doc['refused']}."))
    elif doc["gone"]:
        out.append(("warn", "The file has gone." if doc["gone"] == "gone" else "The file is not a regular file."))
    if doc and doc.get("text"):
        out.append(("doc", doc["text"]))
    return out


def boxed(screen) -> bool:
    """A full-screen item with its own answer box: a ThreadView, or a doc item's DocView."""
    return isinstance(screen, ThreadView) or isinstance(screen, DocView) and screen.sid is not None


def doc_thread_blocks(found) -> list[tuple[str, str]]:
    """A doc's thread: its messages alone (thread_blocks without the item's head and body,
    which for a doc is its path), oldest first."""
    return thread_blocks(found)[2:] if found is not None else []


def quote_of(md: str, line: int) -> str:
    """The first line of a doc's block (its source line), as a comment on it quotes it: its
    markdown markers off (a heading's #, a list's bullet, a quote's >, emphasis), cut to QUOTE_CUT."""
    lines = md.splitlines()
    text = lines[line] if 0 <= line < len(lines) else ""
    text = re.sub(r"^\s*(?:#+\s*|>+\s*|[-*+]\s+|\d+[.)]\s+)", "", text).replace("**", "").replace("`", "").strip()
    return text if len(text) <= QUOTE_CUT else text[:QUOTE_CUT - 1].rstrip() + "…"


def quoted(quote: str | None, text: str) -> str:
    """A comment on a doc, with the line it's about quoted first, if any."""
    return f'> "{quote}"\n\n{text}' if quote else text


class DocTabs(Static):
    """A doc's tabs when tabbed (.plan/docs-section.md 2b): Doc, Thread (with its count of
    new replies), and Editor while the editor is open. A click on one shows it; so do
    Ctrl+PageUp and Ctrl+PageDown (WheelhouseApp.action_doc_tab)."""

    def show(self, tabs: list[tuple[str, str]], current: str) -> None:
        text = Text()
        for key, label in tabs:
            here = key == current
            text.append(f"[ {label} ]" if here else f"  {label}  ",
                        Style(color="#ffd300" if here else "#999999", bold=here) + Style.from_meta({"tab": key}))
            text.append(" ")
        self.update(text)

    def on_click(self, event: events.Click) -> None:
        if tab := event.style.meta.get("tab"):
            self.app.pick_doc_tab(tab)


class DocPanes:
    """A doc item's viewer, thread and editor where it shows, Detail or full screen (DocView),
    laid out (.plan/docs-section.md 2): split, the doc over its thread and the answer box, or
    with no comment yet over the box alone; tabbed, one of Doc, Thread (with the box) and,
    while it's open, Editor. The editor open in split takes the thread's and the box's place
    (box_shown: the send bar's paint hides the box). Anything else shown there: the doc's
    widgets put away. Sizes are set only as the layout changes, so a splitter dragged keeps
    its place. `tab` is the tab shown when tabbed, back to Doc for another doc."""

    def __init__(self, root: Widget, prefix: str):
        q = root.query_one
        self.tabs, self.viewer = q(f"#{prefix}-tabs", DocTabs), q(f"#{prefix}", Transcript)
        self.viewer_scroll, self.editor = q(f"#{prefix}-scroll"), q(f"#{prefix}-editor", DocEditor)
        self.thread, self.thread_scroll = q(f"#{prefix}-thread", Transcript), q(f"#{prefix}-thread-scroll")
        splitters = {s.key: s for s in root.query(Splitter)}
        self.editor_splitter, self.thread_splitter = splitters["editor"], splitters[DOC_THREAD]
        self.tab, self.tab_for, self.laid, self.text = DOC_TAB, None, None, None

    def tab_names(self) -> list[str]:
        """The tabs there are: Editor only while the editor is open."""
        return [DOC_TAB, THREAD_TAB] + ([EDITOR_TAB] if self.editor.key is not None else [])

    def box_shown(self, layout: str) -> bool:
        """Whether the answer box shows: split with the editor shut, or tabbed on Thread."""
        if layout == SPLIT:
            return self.editor.key is None
        return self.tab == THREAD_TAB

    def paint(self, app: "WheelhouseApp", doc) -> bool:
        """The doc item's thread (its messages, following the newest), then the layout for
        it, or with none (doc None) the doc's widgets put away. Whether the layout changed."""
        found = app.client.thread(doc["session_id"], doc["ref"]) if doc is not None else None
        blocks = doc_thread_blocks(found)
        if doc is not None and self.viewer is app.detail:   # Detail's: its ids clickable (#274)
            blocks = app.link_ids(blocks, doc["session_id"])
        text = "\n\n".join(md for _, md in blocks)
        if text != self.text:
            scroll = self.thread_scroll
            following = scroll.scroll_y >= scroll.max_scroll_y - 1
            self.text = text
            self.thread.update(render(blocks))
            if following:
                app.call_after_refresh(scroll.scroll_end, animate=False)
        return self.lay(app, doc, bool(blocks))

    def lay(self, app: "WheelhouseApp", doc, said: bool) -> bool:
        editing = self.editor.key is not None
        key = doc and item_key(doc)
        if key != self.tab_for:   # another doc: its Doc tab first
            self.tab, self.tab_for = DOC_TAB, key
        if self.tab == EDITOR_TAB and not editing:   # the editor closed: the thread back
            self.tab = THREAD_TAB
        tabbed = doc is not None and app.doc_layout == TABBED
        tab = self.tab if tabbed else None
        if tabbed:
            fresh = ordering.field(doc, "new_replies")
            names = {DOC_TAB: "Doc", THREAD_TAB: f"Thread ({fresh} new)" if fresh else "Thread", EDITOR_TAB: "Editor"}
            self.tabs.show([(t, names[t]) for t in self.tab_names()], tab)
        laid = (doc is not None, tabbed, tab, editing, said)
        if laid == self.laid:
            return False
        self.laid = laid
        shown = {self.tabs: tabbed, self.viewer_scroll: tab in (None, DOC_TAB),
                 self.thread_scroll: doc is not None and (tab == THREAD_TAB or not tabbed and said and not editing),
                 self.thread_splitter: doc is not None and not tabbed and said and not editing}
        if doc is not None:   # the editor's, while a doc item shows: its own otherwise (DocEditor)
            shown |= {self.editor: editing and tab in (None, EDITOR_TAB), self.editor_splitter: editing and not tabbed}
        for widget, show in shown.items():
            widget.display = show
        if tabbed:   # one tab, the whole of the pane
            self.thread_scroll.styles.height = "1fr"
            self.editor.styles.height = "1fr"
        else:
            self.thread_splitter.apply(share(app.client.setting(LAYOUT + DOC_THREAD)))
            self.editor_splitter.apply(share(app.client.setting(LAYOUT + self.editor_splitter.key)))
        return True


class DocView(Beneath, Screen):
    """One doc full screen, rendered: a doc item's, laid out as in Detail (DocPanes: split or
    tabbed, its thread and answer box, Ctrl+L), with its send bar; or a module's file (`file`,
    (path, title), as show_doc gives it: api.Context.open_doc), with no thread or box. The
    app's refresh tick repaints it, so a change to the file shows while it's open, where it
    was scrolled to."""
    BINDINGS = [Binding("escape", "leave", "Back", key_display="Esc")]

    def __init__(self, sid: str | None = None, ref: str | None = None, file: tuple[str, str] | None = None):
        super().__init__()
        self.sid, self.ref, self.file = sid, ref, file
        self.text = None
        self.box: Compose | None = None
        self.panes: DocPanes | None = None

    def compose(self) -> ComposeResult:
        item = self.sid is not None
        yield hidden(DocTabs(id="docview-tabs"))
        with VerticalScroll(id="docview-scroll", classes="panel"):
            yield Transcript(id="docview", focusable=True)
        yield hidden(Splitter("editor", "#docview-editor", "#docview-scroll", "y", label="editing"))
        yield DocEditor("#docview", "#docview-scroll", lambda: self.sid is not None and self.app.doc_sends_now(self.sid),
                        self.paint, id="docview-editor")
        yield hidden(Splitter(DOC_THREAD, "#docview-thread-scroll", "#docview-scroll", "y", label="thread"))
        with hidden(ConversationScroll(id="docview-thread-scroll", classes="panel")):
            yield Transcript(id="docview-thread")
        if item:   # a doc item's thread is answered here, as a full-screen item's (ThreadView)
            yield Compose(id="docview-answer")
            yield Hint(classes="answer-hint")
            yield SendBar(conversation=True)
        yield SteadyFooter()

    def on_mount(self) -> None:
        self.query_one("#docview-scroll").can_focus = False   # the transcript's keys scroll it
        self.view, self.editor = self.query_one("#docview", Transcript), self.query_one("#docview-editor", DocEditor)
        self.panes = DocPanes(self, "docview")
        app = self.app
        if self.sid is not None:
            self.box = self.query_one("#docview-answer", Compose)
            app.keep_unsent(app.answer, app.box_target, None)   # the inbox box's text, this doc's included
            app.box_target = None
            app.keep_unsent(self.box, None, (self.sid, self.ref))
        self.paint()
        app.paint_sendbar()
        app.paint_quote()
        self.set_focus(self.view)

    def action_leave(self) -> None:
        """Esc: back to the inbox. First, with the editor open (and Esc not its own, as it is
        with focus there), the editor closed; in an empty box under a quote, the quote dropped."""
        editor = self.query_one("#docview-editor", DocEditor)
        if editor.key is not None:
            editor.action_close_editor()
            return
        app = self.app
        if self.box is not None and self.focused is self.box and not self.box.text.strip() \
                and app.doc_quotes.pop((self.sid, self.ref), None):
            app.paint_quote()
            return
        if self.box is not None:
            app.keep_unsent(self.box, (self.sid, self.ref), None)
        app.pop_screen()
        app.retarget()

    @on(Transcript.DocClicked)
    def edit(self, event: Transcript.DocClicked) -> None:
        event.stop()
        self.app.doc_clicked(event, self.query_one("#docview-editor", DocEditor))

    def paint(self) -> None:
        """Repainted by the app's refresh, which can reach it as the app ends, its widgets
        going: then nothing. The viewer and editor are held, not queried, for that."""
        view, editor = getattr(self, "view", None), getattr(self, "editor", None)
        if view is None or editor is None or not view.is_attached or self.panes is None:
            return
        item = None
        if self.file:
            read = self.app.client.read_doc(self.file[0])
            blocks, gone = file_blocks(*self.file, read), (read.get("gone") or "" if read else "")
            view.doc_path, view.doc_mtime = os.path.realpath(self.file[0]), mtime_of(read)
        else:
            item, doc = self.app.client.item(self.sid, self.ref), self.app.client.document(self.sid, self.ref)
            blocks, gone = doc_blocks(item, doc), (doc["gone"] or "" if doc else "")
            view.doc_path, view.doc_mtime = doc_path(item, doc), mtime_of(doc)
        view.doc_key = ("file", self.file[0]) if self.file else (self.sid, self.ref)
        blocks = editor.shown_in(blocks, view.doc_path, gone, view.doc_mtime)
        text = "\n\n".join(md for _, md in blocks)
        if text != self.text:
            self.text = text
            view.update(render(blocks))   # posted again: where it was scrolled to stays
        if self.panes.paint(self.app, item) and self.app.screen is self:
            self.app.paint_sendbar()


@dataclasses.dataclass(frozen=True)
class DocSave:
    """A doc's save asked (WheelhouseApp.save_doc): the text, the mtime it goes from, what runs
    once it's saved (thens) or ends unsaved (faileds), whether forced, and since (doc_written)."""
    text: str
    mtime: int | None
    thens: list
    faileds: list
    force: bool
    since: tuple


@dataclasses.dataclass(frozen=True)
class DocEdit:
    """A doc's unsaved edits, kept by its path (DocEditor.edits): the file's text they began
    from and its mtime then (a save's base), the buffer, the buffer as last rendered
    (Ctrl+Enter), the cursor, and whether the file has changed on disk since `base` was read
    (said once; the save then asks Overwrite, Reload or Cancel)."""
    base: str
    text: str
    shown: str
    cursor: tuple[int, int]
    changed: bool = False
    gone: str = ""   # the file gone since ("gone"), or no longer a regular file: why, till it's back
    mtime: int | None = None   # the file's mtime_ns when base was read; None if it wasn't there


def mtime_of(doc) -> int | None:
    """A doc's mtime_ns as read (its stamp, mtime_ns:size), None if it couldn't be."""
    stamp = doc.get("stamp") if isinstance(doc, dict) and not doc.get("gone") else None
    return int(stamp.split(":")[0]) if isinstance(stamp, str) and ":" in stamp else None


def carried(old: str, new: str, line: int, added: int | None = -1) -> int | None:
    """A line of new's, as the line of old's it was: through the lines the two share, or for
    one changed, where that change starts in old. One only new has (added) is that too,
    unless `added` says otherwise: None says it isn't in old. The viewer's map is of the text
    last rendered, the cursor in the buffer: each maps to the other."""
    if old == new:
        return line
    a, b = old.splitlines(), new.splitlines()
    for tag, i1, _, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if j1 <= line < j2:
            return i1 + line - j1 if tag == "equal" else i1 if tag != "insert" or added == -1 else added
    return len(a)


EDITED = ("edited", "Ctrl+S saves")   # the pane's title while there are unsaved edits: what they are, what to do
# Ctrl+S with text in the focused box, likely a Ctrl+Enter missed (Doug, #271): the first press says so
# and sends nothing; a second within CTRL_S_AGAIN seconds (the toast's life), the text unchanged, sends
CTRL_S_HINT = "Did you mean Ctrl+Enter? Hit Ctrl+S again if you meant to send the queue"
CTRL_S_AGAIN = 5.0


class DocEditor(FollowsCursor):
    """A doc's editor (.plan/modules.md, "Viewing and editing a doc", Q106): a lower split of
    the viewer it edits (`viewer`, a Transcript's selector), under a splitter kept as
    layout.editor, opened by a click on the rendered doc with its cursor on the clicked
    block's first source line. While it's open the viewer renders its buffer as of the last
    Ctrl+Enter (shown_in), not the file. `pane` is the selector of the pane whose title says
    `edited · Ctrl+S saves` while there are unsaved edits; `immediate` says whether the doc's
    session sends at once (a doc of no session's, a module's, behaves as Queued); `repaint`
    paints the viewer again. Ctrl+S saves (WheelhouseApp.save_doc), and Ctrl+Enter in
    Immediate mode; Esc with unsaved edits asks Save, Discard or Keep editing, as the
    selection moving off the doc does (follow).

    The two keep step: the viewer scrolled moves the editor's scroll (never its cursor) to
    the block at the viewer's middle; the cursor moved into another block scrolls the viewer
    the least that shows it. `syncing` names the side driving a sync, set before the other
    side is scrolled (with animate=False) and cleared after the refresh: each side's handler
    returns while the other's mark is set, so one sync is one scroll on each side."""
    BINDINGS = [Binding("ctrl+enter", "render_edits", "Show the edits", show=False),
                Binding("ctrl+j", "render_edits", "Show the edits", show=False),   # Ctrl+Enter, as most terminals send it
                Binding("ctrl+s", "save_doc", "Save", show=False),   # the doc's, never the session's queue
                Binding("escape", "close_editor", "Close the editor", show=False)]

    def __init__(self, viewer: str, pane: str, immediate: Callable[[], bool], repaint: Callable[[], None], **kwargs):
        super().__init__(language="markdown", soft_wrap=True, **kwargs)
        self.viewer, self.pane = viewer, pane
        self.immediate, self.repaint = immediate, repaint
        self.display = False
        self.key = None   # the doc open, as its viewer's doc_key; None while closed
        self.path: str | None = None   # ... and its file, which its kept buffer goes by (edits)
        self.base = ""   # the doc's text when the editor opened: edits are what differs from it
        self.mtime: int | None = None   # ... and its file's mtime_ns then, or at the last save: a save's base
        self.came: tuple[str, str] | None = None   # the module's doc (path, title) it opened on, to go back to
        self.shown: str | None = None   # the buffer the viewer renders (the last Ctrl+Enter's)
        self.syncing: str | None = None   # the side driving a sync under way: "viewer" or "editor"
        self.block: tuple[int, int] | None = None   # the rows of the block the cursor was last in
        self.anchor: tuple[int, int] | None = None   # (source line, screen row) a render keeps
        self.title: str | None = None   # the pane's own title, while edited shows on it
        self.titled: str | None = None   # ... and the title last set, own and marks
        # a doc item's file (as posted) and title, granted when it opened (Hub.grant_doc): still
        # shown and saved by its path once the item goes with its session (#293)
        self.granted: tuple[str, str] | None = None

    def on_mount(self) -> None:
        # held, not queried: the app's refresh paints through here (shown_in, paint_title),
        # and may come before this mounts or after it's gone (a screen popped, the app ending)
        self.held = (self.screen.query_one(self.viewer, Transcript), self.screen.query_one(self.pane))
        self.watch(self.view.parent, "scroll_y", self.viewer_scrolled, init=False)

    # the widgets it works with

    held: tuple[Transcript, Widget] | None = None   # its viewer and pane, once mounted

    @property
    def live(self) -> bool:
        """Mounted, in the DOM, with its viewer and pane: what the refresh's paths here ask
        before touching a widget."""
        return self.held is not None and self.is_attached

    @property
    def view(self) -> Transcript:
        return self.held[0]

    @property
    def splitter(self) -> Splitter:
        return next(s for s in self.parent.query_children(Splitter) if s.key == "editor")

    @property
    def edited(self) -> bool:
        return self.key is not None and self.text != self.base

    @property
    def edits(self) -> "dict[str, DocEdit]":
        """Every doc's unsaved edits, by its path, kept for the app's life: the Detail
        editor's and full screen's alike."""
        return self.app.doc_edits

    def stash(self) -> None:
        """The buffer kept under the doc's path while it differs from the file's text, so it
        outlives the editor closing as another doc shows; dropped once it doesn't."""
        if self.path is None:
            return
        if self.text != self.base:
            old = self.edits.get(self.path)
            self.edits[self.path] = DocEdit(self.base, self.text, self.shown, self.cursor_location,
                                            bool(old and old.changed), old.gone if old else "", self.mtime)
        else:
            self.edits.pop(self.path, None)

    # opening, following and closing

    def open_at(self, row: int) -> None:
        """A click on the viewer's row: the editor opens with the cursor on the first source
        line of the block there (or the nearest), that line about its middle, or if it's open
        on this doc, moves there. The viewer keeps the clicked row where it was on screen if
        it still shows once the editor takes its room, else scrolls it into view."""
        view = self.view
        line = view.line_at(row)
        if line is None:
            return
        cursor = self.cursor_location
        if self.key != view.doc_key:
            self.key, self.path = view.doc_key, view.doc_path
            kept = self.edits.get(self.path)
            cursor = self.opened(view) or cursor
            self.call_after_refresh(self.reveal, row, row + 1, "viewer")   # once the viewer has shrunk
        self.focus()
        # the clicked block's line in the buffer (the viewer shows `shown`); one the edits
        # took out, the cursor where it was. Once the editor has its height
        at = carried(self.text, self.shown, line, added=None)
        self.call_after_refresh(self.place, *((at, 0) if at is not None else cursor))

    def opened(self, view: Transcript) -> tuple[int, int] | None:
        """Opened on the doc the viewer shows: its kept edits' buffer, base and cursor (which it
        returns) if it has them, else the file's text as shown, with the mtime it was read at."""
        self.key, self.path = view.doc_key, view.doc_path
        self.granted = self.app.grant_doc(*self.key) if self.key and self.key[0] != "file" else None
        kept, cursor = self.edits.get(self.path), None
        if kept is not None:   # edits kept from before: the buffer, and edited, back
            self.base, self.shown, self.mtime, cursor = kept.base, kept.shown, kept.mtime, kept.cursor
            self.load_text(kept.text)
        else:
            self.base = self.shown = next((md for who, md in view.blocks if who == "doc"), "")
            self.mtime = view.doc_mtime
            self.load_text(self.base)
        splitter = self.splitter
        splitter.display = self.display = True
        splitter.apply(share(self.app.client.setting(LAYOUT + splitter.key)))
        self.paint_title()
        return cursor

    def resume(self, path: str, came: tuple[str, str] | None = None) -> None:
        """Opened again on the doc at `path`, which its viewer shows, with the edits kept for
        it, the cursor where it was: Keep editing, once the selection has gone back to it
        (WheelhouseApp.leaving). came: a module's doc's path and title, gone back to again if
        the selection moves off. One that couldn't be gone back to (gone) says where its
        edits are, never leaving them unsaid."""
        if path not in self.edits or not self.live:
            return
        if self.view.doc_path != path:
            self.app.notify(f"{os.path.basename(path)} couldn't be shown again: its unsaved edits are kept, and "
                            "show when you open it", severity="warning")
            return
        if self.key is not None:
            return
        cursor = self.opened(self.view)
        self.came = came
        self.app.repaint_doc()   # laid out for it now, as a click opening it is: the box hidden, not at the next tick
        self.focus()
        self.call_after_refresh(self.place, *cursor)

    def place(self, line: int, column: int = 0) -> None:
        """The cursor to a place in the source, scrolled to the editor's middle: driven by
        the viewer, so the viewer doesn't follow it. Not once closed meanwhile (a double-click's
        second press, WheelhouseApp.undo_click)."""
        if self.key is None:
            return
        line = min(line, self.document.line_count - 1)
        self.block = self.view.block_rows(carried(self.shown, self.text, line))
        self.mark("viewer")
        self.move_cursor((line, column), center=True)

    def follow(self, key) -> None:
        """The viewer shows a doc (key, its doc_key, or None): a different one closes the
        editor; with unsaved edits, kept (stash) while the app asks Save, Discard or Keep
        editing (WheelhouseApp.leaving), so they're never left in a hidden editor. The same
        one, edited meanwhile in another editor (full screen's), takes those edits up, or
        closes if they were discarded there."""
        if self.key is None or not self.live:
            return
        if key != self.key:
            left, path, back = self.edited, self.path, ("show", *self.came) if self.came else ("item", *self.key)
            granted = self.granted
            self.stash()
            self.close()
            if left:
                self.app.call_later(self.app.leaving, self, path, back, granted)
        elif (kept := self.edits.get(self.path)) is None and self.text != self.base:
            self.close()
        elif kept is not None and (kept.text, kept.shown) != (self.text, self.shown):
            self.shown = kept.shown
            self.load_text(kept.text)
            self.move_cursor(kept.cursor)
            self.paint_title()

    def close(self) -> None:
        """Closed: the viewer shows the doc as it's kept (shown_in), and has the focus."""
        if self.key is None:
            return
        refocus = self.has_focus
        self.key = self.path = self.shown = self.block = self.anchor = self.mtime = self.came = self.granted = None
        self.splitter.display = self.display = False
        self.paint_title()
        self.repaint()
        if refocus and self.view.can_focus:
            self.view.focus()

    def shown_in(self, blocks: list[tuple[str, str]], path: str | None, gone: str = "",
                 mtime: int | None = None) -> list[tuple[str, str]]:
        """A doc's blocks as the viewer shows them: the doc's text (at `path`) its buffer as
        of the last Ctrl+Enter, while the editor is open on it or its edits are kept. The
        file changed on disk meanwhile: kept edits stay, said once and in the title; with
        none, the editor open takes up the file's new text. The file gone, or no longer a
        regular file (`gone`, as the read says), likewise, as `file gone`, until it's back,
        when what it's back with is checked as a change. `mtime`: the file's as read, the
        base an editor taking up its text saves against."""
        on_disk = next((md for who, md in blocks if who == "doc"), None)
        if not self.live:   # not mounted yet, or gone: the blocks as they are
            return blocks
        if path is not None and path == self.path and self.key is not None and not self.edited \
                and on_disk is not None and on_disk != self.base:
            cursor = self.cursor_location
            self.base = self.shown = on_disk
            self.mtime = mtime
            self.load_text(on_disk)
            self.move_cursor(cursor)
        same = path is not None and not gone and mtime is not None and on_disk is not None
        if same and path == self.path and self.key is not None and on_disk == self.base and mtime != self.mtime:
            self.mtime = mtime   # rewritten unchanged (a touch, a session posting it again): no change to ask about
            self.stash()
        kept = self.edits.get(path) if path is not None else None
        if same and kept is not None and on_disk == kept.base and kept.mtime != mtime:
            kept = self.edits[path] = dataclasses.replace(kept, mtime=mtime)
        if kept is not None and gone and kept.gone != gone:
            kept = self.edits[path] = dataclasses.replace(kept, gone=gone)
            what = "has gone from disk" if gone == "gone" else "is no longer a regular file"
            self.app.notify(f"{os.path.basename(path)} {what} since you started editing; "
                            "your edits are kept", severity="warning")
        elif kept is not None and not gone and kept.gone:   # back (an atomic save, a checkout)
            kept = self.edits[path] = dataclasses.replace(kept, gone="")
        if kept is not None and not gone and not kept.changed and on_disk is not None and on_disk != kept.base:
            kept = self.edits[path] = dataclasses.replace(kept, changed=True)
            self.app.notify(f"{os.path.basename(path)} changed on disk since you started editing; "
                            "your edits are kept", severity="warning")
        self.paint_title()
        text = self.shown if self.key is not None and path == self.path else kept.shown if kept else None
        if text is None:
            return blocks
        out = [(who, text if who == "doc" else md) for who, md in blocks]
        return out if any(who == "doc" for who, _ in blocks) else out + [("doc", text)]

    def paint_title(self) -> None:
        """`edited · Ctrl+S saves` in the pane's title while the doc it shows has unsaved edits,
        open here or kept, and `file changed` (or `file gone`) once its file has changed on
        disk since."""
        if not self.live:
            return
        pane = self.held[1]
        if self.title is None:
            self.title = self.titled = pane.border_title or ""
        kept = self.edits.get(self.view.doc_path) if self.view.doc_path else None
        marks = EDITED[:1] if self.edited or kept else ()
        marks += ("file gone",) if kept and kept.gone else ("file changed",) if kept and kept.changed else ()
        marks += EDITED[1:] if marks else ()
        title = " · ".join(t for t in (self.title, *marks) if t) or None
        if title != self.titled:   # set only when it changes: setting it redraws the pane
            self.titled = pane.border_title = title

    # keys

    def action_render_edits(self) -> None:
        """Ctrl+Enter: the viewer renders the buffer, the block holding the cursor kept on
        its row on screen; in Immediate mode it saves too."""
        line = self.cursor_location[0]
        rows, scroll = self.view.block_rows(carried(self.shown, self.text, line)), self.view.parent
        self.anchor = (line, rows[0] - scroll.scroll_y) if rows and isinstance(scroll, VerticalScroll) else None
        self.shown = self.text
        self.stash()
        self.repaint()
        self.view.on_laid = self.anchored   # if it renders off the loop
        self.call_after_refresh(self.anchored)
        if self.immediate():
            self.action_save_doc()

    def anchored(self) -> None:
        """After a render, the cursor's block back on the screen row it had."""
        if self.anchor is None or (rows := self.view.block_rows(self.anchor[0])) is None:
            return   # rendering off the loop: on_laid comes back
        line, at = self.anchor
        self.anchor = self.view.on_laid = None
        self.block = rows
        self.mark("editor")
        self.view.parent.scroll_to(y=max(rows[0] - at, 0), animate=False, immediate=True)

    def action_save_doc(self, then: Callable[[], None] | None = None) -> None:
        """Ctrl+S: the buffer saved to the doc's file through the daemon (WheelhouseApp.save_doc),
        against the mtime it was read at; then `then`, once saved."""
        if self.key is None:
            return
        self.stash()
        self.app.save_doc(self.path, self.text, self.mtime, then, editor=self)

    def action_close_editor(self) -> None:
        """Esc: closed, asking first with unsaved edits: Save (the default), and closed once
        saved, Discard (their buffer dropped) or Keep editing."""
        if not self.edited:
            self.discard()
            return

        def answered(choice: str | None) -> None:
            if choice == "save":
                self.action_save_doc(self.close)
            elif choice == "discard":
                self.discard()
        self.app.push_screen(LeaveEdits(), answered)

    def discard(self) -> None:
        """Closed, its buffer dropped, and every view of the doc at once (dropped)."""
        if self.path is not None:
            dropped(self.app, self.path)
        self.close()

    def saved(self, path: str, text: str, mtime: int | None, reloaded: bool = False, keep: bool = False) -> None:
        """Its doc, at `path`, now `text` on disk at `mtime` (a save, or a Reload): the base
        a save goes from. Saved, the buffer stays as it is, the viewer showing it; reloaded,
        the buffer is the file's text. With keep, a buffer typed in since the save was asked
        stays, edited, kept as unsaved edits are (stash), never lost (#391)."""
        if self.key is None or self.path != path:
            return
        self.base = text
        self.mtime = mtime
        if keep and not reloaded and self.text != text:
            self.stash()
            self.paint_title()
            return
        if reloaded or self.text != text:
            cursor = self.cursor_location
            self.load_text(text)
            self.move_cursor(cursor)
        self.shown = text
        self.paint_title()

    # keeping step

    def mark(self, driver: str) -> None:
        """A sync driven from `driver` under way, until the refresh after it."""
        self.syncing = driver
        self.call_after_refresh(self.unmark, driver)

    def unmark(self, driver: str) -> None:
        if self.syncing == driver:
            self.syncing = None

    def viewer_scrolled(self) -> None:
        """The viewer scrolled (wheel, keys, scrollbar): the editor's scroll, not its
        cursor, brings the source of the block at the viewer's middle to its own middle."""
        if self.key is None or self.syncing == "editor":
            return
        scroll = self.view.parent
        line = self.view.line_at(round(scroll.scroll_y) + scroll.scrollable_content_region.height // 2)
        if line is None:
            return
        y = self.wrapped_document.location_to_offset((min(line, self.document.line_count - 1), 0)).y
        self.mark("viewer")
        self.scroll_to(y=max(y - self.scrollable_content_region.height // 2, 0), animate=False, immediate=True)

    def on_text_area_selection_changed(self, event: TextArea.SelectionChanged) -> None:
        """The cursor moved into another block (typing, arrows, a click here): the viewer
        scrolls the least that shows it. Within one block nothing moves."""
        if self.key is None:
            return
        self.stash()
        rows = self.view.block_rows(carried(self.shown, self.text, self.cursor_location[0]))
        if rows is None or rows == self.block:
            return
        self.block = rows
        if self.syncing != "viewer":   # while the viewer drives, its block noted, the viewer left be
            self.reveal(*rows, "editor")

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        self.stash()
        self.paint_title()

    def reveal(self, start: int, end: int, driver: str) -> None:
        """The viewer scrolled the least that shows rows [start, end): their top at its top
        if they don't fit."""
        scroll = self.view.parent
        top, height = round(scroll.scroll_y), scroll.scrollable_content_region.height
        if start >= top and end <= top + height:
            return
        y = start if start < top or end - start > height else end - height
        self.mark(driver)
        scroll.scroll_to(y=y, animate=False, immediate=True)


PERMISSION_HINT = "Allow, Always or Deny above (1, 2, 3), at once"
DENY_HINT = "Enter denies with the reason above (empty: a plain deny) · Esc goes back to Allow, Always or Deny"
COMPACT_HINT = ("1 Compact or 2 Leave it, then 3 just compact, 4 send the queue or 5 park (outside the box) · "
                "type instructions for the compaction here if you like (none: the session is asked what to keep): "
                "Ctrl+Enter compacts with them")


def hint(sends: str) -> str:
    """The line under an answer box. sends: what Ctrl+Enter does for the session in context
    by its mode, queue or send. Ctrl+S and Alt+S on one that isn't running ask first to
    Unpark or Relaunch it (#221): the dialog says which, so the line stays short."""
    ctrl_s = " · Ctrl+S: send queue"
    alt_s = " · Alt+S: send" if sends == "queue" else ""
    return f"Ctrl+Enter: {sends}{alt_s}{ctrl_s} · Ctrl+R: edit last queued"


class TitleBar(Static):
    """The title: one of a few looks, its shimmer's phases and the daemon out of reach. A
    look already shown is not shown again, and each look's line is drawn once and recalled:
    the shimmer moves ten times a second, and drawing it afresh each time was a good part of
    what the app cost while idle."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.look: object = None   # what shows, as show was given it
        self.lines: dict[tuple, Strip] = {}   # each look's lines as drawn, for one size, style and selection
        self.lines_for: tuple | None = None

    def show(self, look: object, content: Text) -> None:
        """Show `content`, which `look` names: nothing to do if it already shows."""
        if look != self.look:
            self.look = look
            self.update(content, layout=False)

    def render_line(self, y: int) -> Strip:
        drawn_for = (self.size, self.visual_style, self.text_selection)
        if drawn_for != self.lines_for:
            self.lines, self.lines_for = {}, drawn_for
        key = (self.look, y)
        line = self.lines.get(key)
        if line is None:
            line = self.lines[key] = super().render_line(y).simplify()   # the shimmer's letters in pairs share a colour: a segment a pair
        return line


class TourBadge(Static):
    """The title row's right-hand end (.plan/tutorial-overhaul.md): what the tour has to offer
    once its invite has gone, or a tour paused (BADGES). A click is Alt+T (WheelhouseApp.action_tour)."""

    text = ""   # what it says: nothing, hidden

    def on_click(self, event: events.Click) -> None:
        event.stop()
        self.app.take_tour()   # a click always does, whatever has focus (D141)


# the badge's words by what the tour offers (tour.opening): n, the new tips a top-up brings
BADGES = {PAUSED: "Tour paused · Alt+T", TOUR: "Tour · Alt+T", TOPUP: "Tour: {n} new · Alt+T", NOTES: "What's new · Alt+T"}


class Hint(Label):
    """Under an answer box: what the keys do, or emoji suggestions while a :code: is typed,
    each taken by a click (#201), into the box that suggested it."""

    def __init__(self, **kwargs):
        super().__init__(hint("queue"), **kwargs)
        self.base, self.suggesting = hint("queue"), None
        self.box: Compose | None = None   # the box whose suggestions show

    def set_base(self, text: str) -> None:
        if text != self.base:
            self.base = text
            if self.suggesting is None:
                self.update(text)

    def suggest(self, box: "Compose", found: list[tuple[str, str]], chosen: int = 0) -> None:
        # called on every key typed: most change nothing, and an update lays out the screen
        shown = (tuple(found), chosen) if found else None
        if shown != self.suggesting:
            self.suggesting, self.box = shown, box
            self.update(self.base if shown is None else Content.from_markup("  ".join(   # no code holds [ or ]
                f"[{'reverse ' * (i == chosen)}@click=take({i})]{g} :{c}:[/]" for i, (c, g) in enumerate(found))
                + "   ↑↓ choose · Tab, Enter or a click takes it"))

    def action_take(self, at: int) -> None:
        """A click on a suggestion: it in the box, in place of the code typed."""
        if self.box is not None:
            self.box.take_suggestion(at)


# where focus is on one of these, Enter is its own (a button presses, a list or radio set picks,
# a multi-line box takes a new line), not a dialog's ACTION
OWN_ENTER = (Button, TextArea, DataTable, OptionList, DirectoryTree, Select, RadioSet)


class WrapCheckbox(Checkbox):
    """A Checkbox whose caption wraps at the dialog's width, the dialog growing with it, as a
    .dialog-prompt does (#353): Textual's keeps to one line, cut with an ellipsis. Its
    following lines start under the caption's first, not under the box."""
    DEFAULT_CSS = "WrapCheckbox { width: 1fr; height: auto; }"

    def lines(self, width: int) -> list[Content]:
        """The caption wrapped beside the box and its gap, a cell kept at the end as Textual's."""
        return self._label.wrap(max(1, width - self._button.cell_length - 2))

    def get_content_height(self, container, viewport, width: int) -> int:
        return len(self.lines(width))

    def render(self) -> Content:
        button, style = self._button, self.get_visual_style("toggle--label")
        indent = Content(" " * button.cell_length)
        return Content("\n").join(Content.assemble(button if i == 0 else indent, line.pad(1, 1).stylize_before(style))
                                  for i, line in enumerate(self.lines(self.content_size.width)))


class Dialog(Beneath, ModalScreen):
    """A dialog. Every answer, by key, button or Enter in a box, is action_answer. A key acts
    once the one before it has landed (take_key), so a key typed behind the one that answers
    goes to the screen that answer uncovers, in order. Answered once: a second click finds it
    closed already.

    The keys every dialog shares (#81): Esc, and a click outside the box, answer CANCEL. Enter
    presses the ACTION button, the one answer that isn't a cancel, wherever focus has no Enter
    of its own (OWN_ENTER: a one-line box or a checkbox has none); a dialog of several choices
    has no ACTION, and Enter presses only the focused button. Tab and Shift+Tab go round its
    buttons and boxes in screen order (cycle_focus). One that asks nothing (RESPONSE False)
    closes on Esc, Enter or a click outside. A click outside within GRACE of the dialog
    opening is ignored: a double-click on the button that opened it."""
    CANCEL = None
    ACTION: str | None = None
    RESPONSE = True
    GRACE = 0.4   # seconds
    now = staticmethod(time.monotonic)
    shaded: dict[tuple, Strip] = {}   # each line beneath as tinted (shade), shared by every dialog
    beneath: dict[int, Strip] | None = None   # the rows beneath being drawn (render_lines)
    # each row of a screen as the last dialog just over it drew it, by screen and y, less the rows
    # changed on it since (Beneath): what a dialog's first frame shows beneath (render_lines)
    kept: "weakref.WeakKeyDictionary[Screen, dict[int, Strip]]" = weakref.WeakKeyDictionary()
    shading = False   # beneath drawn as it is now: not on the frame that first shows the box
    opened = 0.0
    # priority: tried before the focus's own Enter, which check_action lets through
    BINDINGS = [Binding("escape", "cancel", show=False), Binding("enter", "enter", show=False, priority=True)]

    def action_answer(self, result=None) -> None:
        if self.is_active:
            self.dismiss(result)

    def action_cancel(self) -> None:
        self.action_answer(self.CANCEL)

    def check_action(self, action: str, parameters) -> bool | None:
        if action == "enter" and self.RESPONSE:
            return self.ACTION is not None and not isinstance(self.focused, OWN_ENTER)
        return True

    def action_enter(self) -> None:
        if self.RESPONSE:
            self.query_one(f"#{self.ACTION}", Button).press()
        else:
            self.action_cancel()

    def on_mount(self) -> None:
        self.opened = self.now()

    def on_screen_resume(self) -> None:
        self.shading = False   # on top again: the box first, as on opening
        self.opened = self.now()   # a spare (WheelhouseApp.spare) was mounted long before it opened

    def on_unmount(self) -> None:
        if type(self) in WheelhouseApp.SPARES:   # closed: the next one built, once the app is idle
            self.app.stock_when_idle()

    made: tuple | None = None   # what compose read of the app (made_of), as it read it

    def made_of(self) -> tuple:
        """What this dialog's compose reads of the app that can change while it runs: a spare
        (WheelhouseApp.spare) made of other values is stale. A dialog in SPARES whose compose
        reads any sets made from this as it reads them."""
        return ()

    def render_lines(self, crop: Region) -> list[Strip]:
        """The screen beneath, shaded, as Textual shades it (BackgroundScreen), but only the
        lines a change beneath touched drawn again, and each line's tint made once for what it
        shows (shade) (#268). Textual's drew and tinted the whole screen beneath again for any
        change there, each frame of the animation: ~100 ms with a big inbox.

        The frame that first shows the box shows beneath it the lines the last dialog over
        this same screen drew (kept), unchanged since, or a plain shade, and the screen beneath is drawn again on the next frame
        (shade_now): the box shows without waiting for the whole screen beneath to be drawn,
        40-50 ms of the ~200 an open took (#385)."""
        cache = self._styles_cache   # the lines it draws again: those marked dirty, or not kept
        fresh = cache._width != self.size.width
        rows = [y for y in crop.line_range if fresh or y in cache._dirty_lines or y not in cache._cache]
        under, width = self.under(), self.size.width
        if self.shading or under is None:
            self.beneath = self.lines_beneath(rows)
            if self.beneath is not None and under is not None:
                Dialog.kept.setdefault(under, {}).update(self.beneath)
        else:
            kept = Dialog.kept.get(under, {})
            self.beneath = {y: line for y in rows if (line := kept.get(y)) is not None and line.cell_length == width}
            self.call_after_refresh(self.shade_now)
        if self.beneath is not None:
            self._dirty_regions.clear()   # Widget.render_line's whole render, never used while this draws
        try:
            return super().render_lines(crop)
        finally:
            self.beneath = None

    def under(self) -> Screen | None:
        """The screen just beneath this one, whose lines it keeps (kept); None when nothing
        shows through it."""
        stack = self.app.screen_stack
        if self not in stack or (at := stack.index(self)) == 0 or self.styles.background.a >= 1:
            return None
        return stack[at - 1]

    def shade_now(self) -> None:
        """The box shown: the screen beneath drawn as it is now, all of it."""
        if not self.shading and self.is_attached:
            self.shading = True
            self.refresh()

    def lines_beneath(self, rows: list[int]) -> dict[int, Strip] | None:
        """The rows of the screen just beneath this one, by y, as its compositor draws them,
        each run of neighbouring rows in one pass; None when nothing shows through (an opaque
        dialog, or none beneath). The screens visible (visible_screen_stack, bottom first) may
        hold this one, when it is drawn as the shade of a dialog over it: the one beneath is
        below it there, and is drawn with only those below it visible, as Textual's own shade
        (Screen.render) pops them one by one."""
        stack = list(visible_screen_stack.get(None) or ())
        if self in stack:
            stack = stack[:stack.index(self)]
        if not stack or self.styles.background.a >= 1:
            return None
        compositor, width, out = stack[-1]._compositor, self.size.width, {}
        below = visible_screen_stack.set(stack[:-1])
        try:
            for _, run in itertools.groupby(enumerate(sorted(rows)), lambda pair: pair[1] - pair[0]):
                ys = [y for _, y in run]
                chops = compositor._render_chops(Region(0, ys[0], width, len(ys)), lambda y: ys[0] <= y <= ys[-1])
                out |= {y: Strip.join([c for c in chops[y].values() if c is not None]) for y in ys if y < len(chops)}
        finally:
            visible_screen_stack.reset(below)
        return out

    def render_line(self, y: int) -> Strip:
        beneath = self.beneath if self.beneath is not None else self.lines_beneath([y])
        if beneath is None:
            return super().render_line(y)
        return self.shade(beneath.get(y) or Strip.blank(self.size.width), self.styles.background,
                          self.visual_style.rich_style)

    @staticmethod
    def shade(line: Strip, colour, under: Style) -> Strip:
        """A line beneath, tinted as BackgroundScreen tints it, on the dialog's own style as
        Textual draws it (Visual.to_strips), kept for what it shows."""
        key = (tuple(line), colour, under)
        if (got := Dialog.shaded.get(key)) is None:
            if len(Dialog.shaded) > 4096:   # lines no longer shown
                Dialog.shaded.clear()
            tinted = Strip(list(BackgroundScreen.process_segments(line, colour)), line.cell_length)
            got = Dialog.shaded[key] = tinted.apply_style(under)
        return got

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:   # the shade around the box, not the box
            event.stop()
            if self.now() - self.opened >= self.GRACE:
                self.action_cancel()


class NewSession(Dialog):
    """Name and ticket are optional; the brief becomes the first prompt. Model and effort
    start at the defaults (models.py), and go to every launch of the session. It opens in a
    tab; in SDK mode alone (features.py) a box offers the wheelhouse's host instead, ticked
    for a tab by default only under WHEELHOUSE_RUNNER=tab.

    For the tour (`tour`, tutorial.form), it opens filled in with the demo's directory, name,
    brief and the default model and effort, the tour's line at its top (`line`). Every field
    stays editable but the directory, as the tour finds its session by directory."""
    ACTION = "launch"

    def __init__(self, tour: dict | None = None, line: str = "") -> None:
        super().__init__()
        self.tour, self.line = tour, line

    def made_of(self) -> tuple:   # cheap, on Alt+N's path: the settings' sources, not the settings read
        client = self.app.client
        return (client.sdk, client.elsewhere, os.environ.get(f"WHEELHOUSE_{features.SESSION_DIR_KEY}"),
                os.environ.get("WHEELHOUSE_RUNNER"), features.env_stamp(),
                json.dumps({k: v for k, v in client.model_choices().items() if k != "fetched_at"}))

    def compose(self) -> ComposeResult:
        # on another machine's daemon (--connect): its directories aren't this machine's, to
        # check or browse here (the daemon checks), and a tab would open on its screen
        self.made = self.made_of()
        sdk, elsewhere = self.made[:2]
        start, runner = str(features.session_dir()), sdk and default_runner(True)
        tour = self.tour or {}
        with Vertical(id="dialog"):
            yield Label("NEW SESSION", classes="dialog-title")
            if self.line:
                yield Label(Text(self.line), id="tour-line")   # plain: [Launch] is the button's name, not markup
            with Horizontal(id="cwd-row"):
                cwd = tour.get("cwd", "" if elsewhere else start)
                yield Input(value=cwd, placeholder="working directory", id="cwd", disabled=bool(tour))
                if not elsewhere and not tour:
                    yield Button("Browse…", id="browse")
            yield Input(value=tour.get("name", ""), placeholder="name (optional)", id="name")
            yield Input(placeholder="ticket: #42, owner/repo#42 or ABC-123 (optional)", id="ticket")
            yield UndoInBounds(tour.get("brief", ""), id="brief")
            with Horizontal(id="model-row"):   # what sonnet resolves to, at high, unless changed (Q50, #434)
                self.choices = {m["id"]: m for m in json.loads(self.made[-1])["models"]}
                model = tour.get("model", json.loads(self.made[-1])["default"])
                model = model if model in self.choices else next(iter(self.choices))
                yield Select([(m["name"], i) for i, m in self.choices.items()], value=model, allow_blank=False, id="model")
                yield Select(self.effort_options(model), value=self.effort_for(model, tour.get("effort")),
                             allow_blank=False, id="effort")
            if sdk:   # the runner choice: SDK mode only (features.py, EXPERIMENTAL)
                yield Checkbox("Open in a terminal tab instead of the wheelhouse",
                               runner == "tab" and not elsewhere, id="tab", disabled=elsewhere)
            with Horizontal(classes="buttons"):
                yield Button("Launch", variant="success", id="launch")
                yield Button("Cancel", id="cancel")

    @on(Button.Pressed, "#launch")
    def launch(self) -> None:
        cwd = self.query_one("#cwd", Input).value.strip()
        if not self.app.client.elsewhere and not os.path.isdir(cwd):
            self.notify(f"no such directory: {cwd}", severity="error")
            return
        # the box there only if SDK mode was on as it opened (made), and is now
        sdk = self.app.client.sdk and self.made[0]
        self.action_answer({"cwd": cwd, "name": self.query_one("#name", Input).value.strip(),
                            "ticket": self.query_one("#ticket", Input).value.strip(),
                            "brief": self.query_one("#brief", TextArea).text.strip(),
                            "runner": "sdk" if sdk and not self.query_one("#tab", Checkbox).value else "tab",
                            "model": self.query_one("#model", Select).value,
                            "effort": self.query_one("#effort", Select).value})

    def effort_options(self, model: str) -> list[tuple[str, str]]:
        return [(e, e) for e in self.choices[model]["efforts"]]

    def effort_for(self, model: str, effort: str | None = None) -> str:
        """effort if the model offers it, else the model's default (Q54)."""
        return effort if effort in self.choices[model]["efforts"] else self.choices[model]["effort"]

    @on(Select.Changed, "#model")
    def model_picked(self, event: Select.Changed) -> None:
        """Another model: Effort goes to that model's default (Q54), from the levels it offers,
        and can be set again."""
        if event.value not in self.choices:
            return
        effort = self.query_one("#effort", Select)
        effort.set_options(self.effort_options(event.value))
        effort.value = self.effort_for(event.value)

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_answer(None)

    @on(Button.Pressed, "#browse")
    def browse(self) -> None:
        box = self.query_one("#cwd", Input)
        self.app.push_screen(PickDirectory(box.value.strip()), lambda path: path and setattr(box, "value", path))



class Folders(DirectoryTree):
    """Directories only. Hidden ones are left out, but for .worktrees, where a branch's
    worktree lives."""

    def process_label(self, label):
        return super().process_label(plain(label))   # a folder's name, never markup

    def filter_paths(self, paths):
        return [p for p in paths if self._safe_is_dir(p) and (not p.name.startswith(".") or p.name == ".worktrees")]


class PickDirectory(Dialog):
    """The new session's working directory, picked from a tree: Enter opens a folder,
    Backspace (or Up) goes to the parent, Ctrl+Enter (or Choose) takes the highlighted one."""
    BINDINGS = [Binding("ctrl+enter", "choose", "Choose", show=False),
                Binding("ctrl+j", "choose", "Choose", show=False),
                Binding("backspace", "up", "Up", show=False)]
    ACTION = "choose"

    def __init__(self, start: str = ""):
        super().__init__()
        start = os.path.expanduser(start)
        self.start = start if os.path.isdir(start) else os.path.expanduser("~")

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("WORKING DIRECTORY", classes="dialog-title")
            yield Label(self.start, id="picked", markup=False)   # a folder's name, never markup
            yield Folders(self.start, id="folders")
            yield Label("Enter opens · Backspace goes up · Ctrl+Enter chooses · Esc cancels",
                        classes="answer-hint")
            with Horizontal(classes="buttons"):
                yield Button("Choose", variant="success", id="choose")
                yield Button("Up", id="up")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self.set_focus(self.query_one(Folders))

    @property
    def picked(self) -> str:
        return str(self.query_one("#picked", Label).content)

    @on(DirectoryTree.NodeHighlighted)
    def highlighted(self, event) -> None:
        if event.node.data is not None:
            self.query_one("#picked", Label).update(str(event.node.data.path))

    @on(Button.Pressed, "#choose")
    def action_choose(self) -> None:
        self.action_answer(self.picked)

    @on(Button.Pressed, "#up")
    def action_up(self) -> None:
        tree = self.query_one(Folders)
        parent = os.path.dirname(os.path.abspath(str(tree.path)))
        tree.path = parent
        self.query_one("#picked", Label).update(parent)

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_answer(None)



class RenameSession(Dialog):
    """A session's name: Enter keeps it, Esc leaves it as it was. Empty clears it, and the
    session shows its directory's name."""
    ACTION = "ok"

    def __init__(self, name: str):
        super().__init__()
        self.current = name

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("RENAME SESSION", classes="dialog-title")
            yield Input(value=self.current, placeholder="name (empty: its directory's name)", id="new-name")
            with Horizontal(classes="buttons"):
                yield Button("Rename", variant="success", id="ok")
                yield Button("Cancel", id="cancel")

    @on(Input.Submitted)
    @on(Button.Pressed, "#ok")
    def ok(self) -> None:
        self.action_answer(self.query_one("#new-name", Input).value.strip())

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_answer(None)


class Ask(Dialog):
    """A line of text asked for a module (api.Context.ask): typed, or one of its suggestions,
    most recent first, picked from the list under the box or completed in it (Right takes
    the completion). Enter sends what's typed, Esc sends nothing; nothing typed sends nothing."""
    ACTION = "ask-ok"

    def __init__(self, prompt: str, suggestions: list[str]):
        super().__init__()
        self.prompt, self.suggestions = prompt, suggestions

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt, classes="dialog-prompt", markup=False)
            yield Input(id="ask-text", suggester=SuggestFromList(self.suggestions, case_sensitive=False))
            yield OptionList(*self.suggestions, id="ask-suggestions", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Send", variant="success", id="ask-ok")
                yield Button("Cancel", id="ask-cancel")

    def on_mount(self) -> None:
        self.query_one("#ask-suggestions").display = bool(self.suggestions)
        self.set_focus(self.query_one("#ask-text", Input))

    @on(Input.Changed, "#ask-text")
    def narrowed(self, event: Input.Changed) -> None:
        """The list narrowed to the suggestions holding what's typed."""
        typed = event.value.strip().casefold()
        shown = [s for s in self.suggestions if typed in s.casefold()]
        options = self.query_one("#ask-suggestions", OptionList)
        options.clear_options()
        options.add_options(shown)
        options.display = bool(shown)

    @on(OptionList.OptionSelected, "#ask-suggestions")
    def picked(self, event: OptionList.OptionSelected) -> None:
        self.action_answer(str(event.option.prompt))

    @on(Input.Submitted, "#ask-text")
    @on(Button.Pressed, "#ask-ok")
    def ok(self) -> None:
        self.action_answer(self.query_one("#ask-text", Input).value.strip() or None)

    @on(Button.Pressed, "#ask-cancel")
    def cancel(self) -> None:
        self.action_answer(None)


class SearchItems(Dialog):
    """The inbox's search popover (#273), over the inbox: a box, the Show hidden checkbox and
    the matches (search.find), on ref and title, updated on every key. Up and Down in the box
    move the highlight, Enter or a click picks; the answer is the item's (session, ref). The
    items are the scope's (the selected session's, else every session's), each with whether
    the inbox shows it now; hidden ones list only with Show hidden on, dimmed."""
    BINDINGS = [Binding("down", "move(1)", show=False), Binding("up", "move(-1)", show=False)]

    def __init__(self, title: str, pool: list[tuple], names: dict[str, str] | None, typed: str,
                 hidden: bool, at: Region) -> None:
        super().__init__()
        self.heading, self.pool, self.names, self.typed, self.hidden, self.at = title, pool, names, typed, hidden, at

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self.heading), classes="dialog-title")
            yield Input(self.typed, id="search-text", placeholder="An id or words of a title",
                        select_on_focus=False)   # the key that opened it kept, the next typed after it
            yield Checkbox("Show hidden", self.hidden, id="search-hidden", compact=True)
            yield OptionList(id="search-results")
            yield Static(id="search-more")

    def on_mount(self) -> None:
        box = self.query_one("#dialog")
        box.styles.offset = (self.at.x, self.at.y)
        box.styles.width = max(40, self.at.width)
        box.styles.max_height = max(12, self.at.height)
        self.set_focus(self.query_one("#search-text", Input))
        self.list_matches()

    def list_matches(self) -> None:
        """The matches for what's typed, from those the toggle lets in."""
        hidden = {item_key(it) for it, gone in self.pool if gone}
        items = [it for it, gone in self.pool if self.hidden or not gone]
        found, more = search.find(items, self.query_one("#search-text", Input).value)
        options = self.query_one("#search-results", OptionList)
        options.clear_options()
        options.add_options([Option(self.row(it, item_key(it) in hidden), id=item_key(it)) for it in found])
        if found:
            options.highlighted = 0
        self.query_one("#search-more", Static).update(
            f"{more} more matched" if more else "" if found else "Nothing matches")

    def row(self, it, gone: bool) -> Text:
        """A match's line: its ref in its kind's colour, title, status, and its session's name
        when searching every session; dimmed if the inbox doesn't show it."""
        parts = [ref_text(it), " ", it["title"], ("  " + it["status"], "dim")]
        if self.names is not None:
            parts.append(("  " + self.names.get(it["session_id"], ""), "italic"))
        line = Text.assemble(*parts)
        if gone:
            line.stylize("dim")
        return line

    @on(Input.Changed, "#search-text")
    def typed_more(self) -> None:
        self.list_matches()

    @on(Checkbox.Changed, "#search-hidden")
    def toggled(self, event: Checkbox.Changed) -> None:
        self.hidden = event.value
        self.app.search_hidden = event.value   # for the run of the app, not saved
        self.list_matches()

    def action_move(self, step: int) -> None:
        options = self.query_one("#search-results", OptionList)
        if options.option_count:
            options.highlighted = max(0, min(options.option_count - 1, (options.highlighted or 0) + step))

    @on(Input.Submitted, "#search-text")
    def enter(self) -> None:
        options = self.query_one("#search-results", OptionList)
        if options.highlighted is not None and options.option_count:
            self.pick(options.get_option_at_index(options.highlighted).id)

    @on(OptionList.OptionSelected, "#search-results")
    def picked(self, event: OptionList.OptionSelected) -> None:
        self.pick(event.option.id)

    def pick(self, key: str) -> None:
        sid, ref = key.split("|")
        self.action_answer((sid, ref))


MODEL_WARNING = ("Changing model drops the prompt cache: the session's next request re-reads the whole "
                 "conversation at the full input price (a change made mid-turn applies inside the running "
                 "turn). Effort stays as it is.")


class ChooseModel(Dialog):
    """A hosted session's model, changed live: Enter takes the highlighted one, Esc leaves it
    as it was. Says first that the cache goes with the old model (Q52)."""
    ACTION = "ok"

    def __init__(self, name: str, current: str | None, choices: dict | None = None):
        super().__init__()
        self.name_, self.current = name, current
        choices = choices or models.catalogue()
        # those offered (#434), and the session's own even if Claude Code no longer offers it
        self.offered = [(m["id"], m["name"]) for m in choices["models"]]
        if current and current not in dict(self.offered):
            self.offered.append((current, choices.get("names", {}).get(current) or models.name(current) or current))

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"MODEL · {self.name_}", classes="dialog-title", markup=False)
            yield Label(MODEL_WARNING, classes="dialog-prompt", id="model-warning")
            yield OptionList(*[f"{label}{' (now)' if i == self.current else ''}" for i, label in self.offered],
                             id="models")
            with Horizontal(classes="buttons"):
                yield Button("Change", variant="warning", id="ok")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        options = self.query_one("#models", OptionList)
        ids = [i for i, _ in self.offered]
        options.highlighted = ids.index(self.current) if self.current in ids else 0
        self.set_focus(options)

    @on(OptionList.OptionSelected, "#models")
    @on(Button.Pressed, "#ok")
    def ok(self) -> None:
        at = self.query_one("#models", OptionList).highlighted
        self.action_answer(None if at is None else self.offered[at][0])

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_answer(None)


def ago(epoch: float, now: float | None = None) -> str:
    mins = int(((now or time.time()) - epoch) // 60)
    return f"{mins}m ago" if mins < 60 else f"{mins // 60}h ago" if mins < 48 * 60 else f"{mins // 1440}d ago"


def mcp_press(server: dict) -> tuple[str, str] | None:
    """A server's button in the MCP servers dialog, (caption, what it asks: host.MCP_DOS),
    or None (disabled: Q3). A claude.ai connector needing sign-in starts it, then, its link
    out, reconnects; a local OAuth one starts it, Claude Code connecting it itself."""
    status, kind = server.get("status"), server.get("kind")
    if status == "disabled":
        return None
    if status == "needs-auth" and not (kind == MCP_CONNECTOR and server.get("link")):
        return "Sign in", "signin"
    return "Reconnect", "reconnect"


MCP_ORDER = {"needs-auth": 0, "failed": 1}   # first in the dialog: those that need you
MCP_TAB = "Runs in a tab: /mcp there manages its MCP servers."


class McpServers(Dialog):
    """A session's MCP servers as its host last saw them (sessions.mcp_status,
    .plan/mcp-on-demand.md), each with its button (mcp_press). Painted again on each refresh
    while it shows (paint), its rows rebuilt only when what the host wrote changes. A Sign in
    pressed here opens its link once the host has it. Closes on Esc, a click outside, or Enter
    on Close, where focus starts; no ACTION, so Enter on a row's button or paste box is theirs."""

    def __init__(self, sid: str):
        super().__init__()
        self.sid = sid
        self.shown: tuple | None = None
        self.signing: set[str] = set()   # servers whose Sign in was pressed here, their link not yet opened

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="wide"):
            yield Label("MCP SERVERS", classes="dialog-title", id="mcp-title", markup=False)
            yield Label("", classes="dialog-prompt", id="mcp-when", markup=False)
            yield VerticalScroll(id="mcp-rows", can_focus=False)   # its buttons and boxes are the stops
            with Horizontal(classes="buttons"):
                yield Button("Close", id="cancel")

    def on_mount(self) -> None:
        super().on_mount()
        self.paint()
        self.set_focus(self.query_one("#cancel", Button))   # Enter closes it; on a row's button or box, it's theirs

    def paint(self) -> None:
        try:
            s = self.app.row(self.sid)
        except SessionGone:
            self.dismiss(None)
            return
        hosted = runner(s) == "sdk" and not s["shell"]
        live = hosted and self.app.client.running(self.sid)
        servers = mcp_servers(s) if hosted else None
        raw = s["mcp_status"] if "mcp_status" in s.keys() else None
        shown = (hosted, live, raw)
        if shown == self.shown:
            return
        self.shown = shown
        self.query_one("#mcp-title", Label).update(f"MCP SERVERS · {display_name(s)}")
        at = json.loads(raw)["at"] if servers is not None else ""
        when = (MCP_TAB if not hosted else
                "Its host hasn't looked yet." if servers is None else
                f"As its host saw them at {at[11:19]}Z." if live else
                f"Not running: as its host last saw them, at {at[:16].replace('T', ' ')}Z. Relaunch it to act on them.")
        self.query_one("#mcp-when", Label).update(when)
        rows = self.query_one("#mcp-rows", VerticalScroll)
        rows.remove_children()   # removed later, so the new rows carry no ids to clash with them
        for i, server in enumerate(sorted((servers or {}).values(),
                                          key=lambda v: (MCP_ORDER.get(v.get("status"), 2), v["name"].lower()))):
            name, status = server["name"], (server.get("status") or "unknown").replace("-", " ")
            kind = "claude.ai" if server.get("kind") == MCP_CONNECTOR else "local"
            said = [x for x in (server.get("error"), server.get("note"), server.get("link")) if x]
            press = mcp_press(server) if live else None
            row = Horizontal(classes="mcp-row")
            rows.mount(row)
            row.mount(Label(Text(f"{name} · {kind} · {status}" + "".join(f"\n  {x}" for x in said)),
                            classes="mcp-text"))
            if press:
                button = Button(press[0], compact=True)
                button.mcp = (press[1], name)
                row.mount(button)
            if live and server.get("waits") and server.get("status") == "needs-auth":
                paste = Input(placeholder=f"{name}: the address the browser ended on, then Enter")
                paste.mcp = ("callback", name)
                rows.mount(paste)
            if name in self.signing and server.get("link"):
                self.signing.discard(name)
                self.app.open_url(server["link"])

    @on(Button.Pressed, ".mcp-row Button")
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        do, name = event.button.mcp
        if do == "signin":
            self.signing.add(name)
        self.app.told(self.app.client.mcp(self.sid, do, name))

    @on(Input.Submitted, "#mcp-rows Input")
    def pasted(self, event: Input.Submitted) -> None:
        event.stop()
        url = event.value.strip()
        if url:
            self.app.told(self.app.client.mcp(self.sid, "callback", event.input.mcp[1], url))
            event.input.value = ""

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_answer(None)


def info_rows(info: dict, names: dict | None = None) -> list[tuple[str, str, bool]]:
    """The session info's rows (Hub.session_info): (label, value, whether it warns). names: the
    daemon's models' (client.model_choices), as this process may have no catalogue of its own."""
    def when(at: str | None) -> str:
        return f"{at[:16].replace('T', ' ')}Z" if at else "not recorded"
    mode = info["mode"] + (", in a shell tab" if info["shell"] else "")
    pending = f" ({info['pending']})" if info.get("pending") else ""
    model = " · ".join(x for x in ((names or {}).get(info["model"]) or models.name(info["model"]) or info["model"], info["effort"]) if x) or "not known"
    if info["mcp_code"] is None:
        mcp = ("not recorded: started on code from before this was tracked" if info["running"] else "not running")
    else:
        mcp = (f"pid {info['mcp_pid']}, code {info['mcp_code']}, started {when(info['mcp_started'])}"
               + (f": stale, the wheelhouse runs {info['code']}; relaunch to pick it up"
                  if info["mcp_stale"] and info["running"] else ""))
    protocol = f"{info['protocol'] or 'none'}, current {info['protocol_now']}" + (
        ": relaunch needed" if info["relaunch"] else "")
    return [("session", info["id"], False), ("name", info["name"], False),
            ("user", f"{info['user']} on {info['machine']}", False), ("directory", info["cwd"], False),
            ("branch", info["branch"] or "not a git repository", False), ("model", model + pending, False),
            ("mode", mode, False), ("started", when(info["started"]), False),
            ("transcript", info["transcript"] or "not found", False),
            ("claude", f"pid {info['claude_pid']}" if info["running"] and info["claude_pid"] else
             "running" if info["running"] else "not running", False),
            ("mcp server", mcp, info["running"] and (info["mcp_stale"] or info["mcp_code"] is None)),
            ("protocol", protocol, info["relaunch"] and info["running"])]


class SessionInfo(Dialog):
    """A session's status info (#242), opened by the stats pane's (i) (api.Context.session_info):
    its id, copied by C or Copy id, who and where it runs, its directory, branch, model, mode,
    start and transcript, and its wheelhouse MCP server's pid and code, flagged when stale.
    Closes on Esc, a click outside, or Enter on Close, where focus starts."""
    BINDINGS = [Binding("c", "copy", "Copy the session id", show=False)]

    def __init__(self, info: dict):
        super().__init__()
        self.info = info

    def compose(self) -> ComposeResult:
        text = Text()
        for i, (label, value, warns) in enumerate(info_rows(self.info, self.app.client.model_choices().get("names"))):
            text.append(("\n" if i else "") + f"{label:<11}", style="#7f7f7f")
            text.append(value, style="bold #ffd300" if warns else "")
        with Vertical(id="dialog"):
            yield Label(f"SESSION INFO · {self.info['name']}", classes="dialog-title", markup=False)
            yield Label(text, classes="dialog-prompt", id="sinfo-rows")
            with Horizontal(classes="buttons"):
                yield Button(Text("Copy id [C]"), id="sinfo-copy")
                yield Button("Close", id="cancel")

    def on_mount(self) -> None:
        super().on_mount()
        self.set_focus(self.query_one("#cancel", Button))

    def action_copy(self) -> None:
        self.app.copy_to_clipboard(self.info["id"])
        self.app.notify("session id copied")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "sinfo-copy":
            self.action_copy()
        else:
            self.action_answer(None)


class AdoptList(KeepColours, DataTable):
    """The sessions Adopt offers: a running one's amber mark kept under the mouse and the
    cursor (#217)."""


class AdoptSession(Dialog):
    """Pick a session to bring into the wheelhouse. A running one must be /exit-ed first:
    the wheelhouse never kills it, and only launches once it has gone."""
    ACTION = "adopt"

    def __init__(self, candidates: list):
        super().__init__()
        self.candidates = {c.id: c for c in candidates}

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="wide"):
            yield Label("ADOPT A SESSION", classes="dialog-title")
            yield AdoptList(id="adopt-list", cursor_type="row")
            yield Input(placeholder="name in the wheelhouse", id="adopt-name")
            yield Label("", id="adopt-hint")
            with Horizontal(classes="buttons"):
                yield Button("Adopt", variant="success", id="adopt")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        table = self.query_one("#adopt-list", DataTable)
        table.add_columns("", "last active", "dir", "title")
        for c in self.candidates.values():
            table.add_row(Text("● running", style="bold #ffd300") if c.running_pid else "",
                          *map(plain, (ago(c.active), c.cwd, c.title or short(c.id))), key=c.id)
        if not self.candidates:
            self.query_one("#adopt-hint", Label).update("No recent sessions to adopt.")
        self.set_focus(table)

    def chosen(self):
        table = self.query_one("#adopt-list", DataTable)
        if not table.row_count:
            return None
        return self.candidates[table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value]

    @on(DataTable.RowHighlighted, "#adopt-list")
    def highlighted(self, event: DataTable.RowHighlighted) -> None:
        c = self.candidates[event.row_key.value]
        self.query_one("#adopt-name", Input).value = c.name or c.named or c.title[:40]
        self.query_one("#adopt-hint", Label).update(
            "Still running: type /exit in its tab, then press Adopt." if c.running_pid else "")

    @on(DataTable.RowSelected, "#adopt-list")
    @on(Button.Pressed, "#adopt")
    def go(self) -> None:
        c = self.chosen()
        if c is None:
            return
        pid = self.app.client.running_pid(c.id)   # check again: it may have exited, or come back
        if pid:
            self.query_one("#adopt-hint", Label).update(
                f"Still running (pid {pid}): type /exit in its tab, then press Adopt.")
            return
        self.action_answer({"candidate": c, "name": self.query_one("#adopt-name", Input).value.strip()})

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_answer(None)



class ForkSession(Dialog):
    """Fork a session (Hub.fork): which of its items move to the fork, all unticked, and
    where its directory is in a linked git worktree, whether the fork works in a new one on a
    new branch (the default; uncommitted changes, if any, stay behind, and it says so) or the
    same one. Answers {"refs", "branch"}, branch None for the same directory."""
    ACTION = "fork-go"

    def __init__(self, plan):
        super().__init__()
        self.plan = plan

    def compose(self) -> ComposeResult:
        plan = self.plan
        with Vertical(id="dialog", classes="wide"):
            yield Label(f"FORK AS {plan.name}", classes="dialog-title", markup=False)
            yield Label("A new session carrying on from this conversation so far; this one carries on too.",
                        classes="dialog-prompt")
            if plan.items:
                yield Label("Tick the items that move to it (they stop being this session's):", classes="dialog-prompt")
                yield SelectionList(*[(f"{ref} [{status}] {title}", ref) for ref, _, status, title in plan.items],
                                    id="fork-items")
            else:
                yield Label("No open question or todo or blocked task to move.", classes="dialog-prompt")
            if plan.tree.linked and plan.branch:   # a new worktree only where git says where the main one is
                with RadioSet(id="fork-where"):
                    yield RadioButton("A new worktree, on a new branch from this one's last commit:", value=True,
                                      id="fork-new")
                    yield RadioButton(Text(f"This worktree, {plan.cwd}"), id="fork-same")
                yield Input(value=plan.branch, placeholder="new branch", id="fork-branch")
                if plan.tree.dirty:
                    yield Label("This worktree has uncommitted changes: a fork in a new worktree won't see them.",
                                classes="dialog-prompt", id="fork-warning")
            with Horizontal(classes="buttons"):
                yield Button("Fork", variant="success", id="fork-go")
                yield Button("Cancel", id="cancel")

    @on(RadioSet.Changed, "#fork-where")
    def where_changed(self, event: RadioSet.Changed) -> None:
        new = event.pressed.id == "fork-new"
        self.query_one("#fork-branch", Input).disabled = not new
        for warning in self.query("#fork-warning"):
            warning.display = new

    @on(Input.Submitted, "#fork-branch")
    @on(Button.Pressed, "#fork-go")
    def go(self) -> None:
        refs = list(self.query_one("#fork-items", SelectionList).selected) if self.plan.items else []
        branch = None
        if self.plan.tree.linked and self.plan.branch and self.query_one("#fork-new", RadioButton).value:
            branch = self.query_one("#fork-branch", Input).value.strip()
            if not branch:
                self.notify("name the new branch, or choose this worktree", severity="error")
                return
        self.action_answer({"refs": refs, "branch": branch})

    @on(Button.Pressed, "#cancel")
    def cancel(self) -> None:
        self.action_answer(None)


class CompactSession(Dialog):
    """Compact a session run in the wheelhouse: instructions for the compaction (optional: none,
    and the session is asked what to keep) and what follows it (THEN_CHOICES). Answers
    {"notes", "then"}, or None."""
    ACTION = "compact-go"

    def __init__(self, name: str):
        super().__init__()
        self.name_ = name

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"COMPACT {self.name_}", classes="dialog-title", markup=False)
            yield Label("Instructions for the compaction (optional: leave it empty and the session is asked "
                        "what to keep):", classes="dialog-prompt")
            yield UndoInBounds(id="compact-notes")
            yield then_radios("compact-dialog-then")
            with Horizontal(classes="buttons"):
                # ids of their own: the app's host buttons (#compact) answer a press that bubbles up
                yield Button("Compact", variant="success", id="compact-go")
                yield Button("Cancel", id="compact-cancel")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()   # answered here: not the app's too
        if event.button.id != "compact-go":
            self.action_answer(None)
            return
        notes = self.query_one("#compact-notes", TextArea).text.strip()
        self.action_answer({"notes": emoji.convert(notes) or None, "then": then_choice(self.query_one(RadioSet))})


class RunCommand(Dialog):
    """Run, on a command item (#257): the command in an editable box, never soft-wrapped (a
    horizontal scrollbar instead) so its line breaks are the real ones, with focus in it so a
    stray Enter edits rather than runs; and whether the output goes back to the session,
    ticked when it asked (want_output). Run checks the box as suggest_command does
    (quickshell.check_command), refusing with the place. While the box is ticked, Run, send now
    (Alt+S, #365) runs it too, its output sent at once whatever the session's mode, as Alt+S
    sends a typed answer; Run's goes as answers do, queued or sent by the mode. Answers
    {"text", "send", "now"}, or None."""
    ACTION = "run-go"
    BINDINGS = [Binding("ctrl+enter", "run", show=False, priority=True),
                Binding("alt+s", "run(True)", show=False, priority=True)]
    DEFAULT_CSS = """
    RunCommand #run-text { height: 22; }
    RunCommand #run-warning { color: #ffd300; padding: 0 0 0 4; }
    RunCommand #run-error { color: #ff2a6d; }
    """

    def __init__(self, ref: str, name: str, why: str, cwd: str, text: str, wanted: bool):
        super().__init__()
        self.ref, self.name_, self.why, self.cwd, self.text, self.wanted = ref, name, why, cwd, text, wanted

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"Run {self.ref} from {self.name_}", classes="dialog-title", markup=False)
            yield Label(self.why, classes="dialog-prompt", markup=False)
            yield Label(f"in {self.cwd}", classes="dialog-note", markup=False)
            yield UndoInBounds(self.text, id="run-text", soft_wrap=False, show_line_numbers=False)
            yield WrapCheckbox(f"Send the output back to {self.name_}" + (" (it asked for it)" if self.wanted else ""),
                               self.wanted, id="run-send")
            yield Label("The output (and the command, if you edit it) goes into the session's transcript: "
                        "untick if it may show secrets.", id="run-warning",
                        markup=False)
            yield Label("", id="run-error", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Run  Ctrl+Enter", variant="success", id="run-go")
                yield Button("Run, send now  Alt+S", variant="primary", id="run-now")
                yield Button("Cancel  Escape", id="run-cancel")

    def on_mount(self) -> None:
        super().on_mount()
        self.send_changed(self.wanted)
        self.query_one("#run-text", TextArea).focus()

    @on(Checkbox.Changed, "#run-send")
    def checked(self, event: Checkbox.Changed) -> None:
        self.send_changed(event.value)

    def send_changed(self, send: bool) -> None:
        """The warning and Run, send now shown only while the output goes back (#365)."""
        self.query_one("#run-warning").display = send
        self.query_one("#run-now").display = send

    def action_run(self, now: bool = False) -> None:
        button = self.query_one("#run-now" if now else "#run-go", Button)
        if button.display:
            button.press()

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id not in ("run-go", "run-now"):
            self.action_answer(None)
            return
        text = self.query_one("#run-text", TextArea).text
        try:
            quickshell.check_command(text)
        except ValueError as e:
            self.query_one("#run-error", Label).update(Text(str(e)))
            return
        send = self.query_one("#run-send", Checkbox).value
        self.action_answer({"text": text, "send": send, "now": send and event.button.id == "run-now"})


class ParkSession(Dialog):
    """Park a session run in the wheelhouse: it writes its handoff notes and parks, then with
    Compact first ticked it is compacted before its host stops, nothing sent after. Ticked by
    default while its prompt cache is warm: a compaction reads the whole context, so a cold
    cache saves nothing. Answers {"compact"}, or None."""
    ACTION = "park-go"

    def __init__(self, name: str, warm: bool):
        super().__init__()
        self.name_, self.warm = name, warm

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"Park {self.name_}? It writes its handoff notes into its items, then stops.",
                        classes="dialog-prompt", markup=False)
            yield Checkbox("Compact first, while its prompt cache is " + ("warm" if self.warm else "cold, which saves nothing"),
                           self.warm, id="park-compact")
            with Horizontal(classes="buttons"):
                yield Button("Park", variant="warning", id="park-go")
                yield Button("Cancel", id="park-cancel")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()   # answered here: not the app's Park too
        self.action_answer({"compact": self.query_one("#park-compact", Checkbox).value}
                           if event.button.id == "park-go" else None)


class FirstSteps(Dialog):
    """The first press of anything that fires a session step with add-ons (Compact, the
    compact question's Compact now, Stop & Forget, or Relaunch, which Unpark goes through),
    before any choice was made: what the wheelhouse tells a session, and the add-ons offered
    (steps.OFFERED), ticked. OK answers {name: ticked}; Esc cancels the press, asked again
    next time. sdk: compaction is named only in SDK mode."""
    ACTION = "steps-ok"

    def __init__(self, sdk: bool):
        super().__init__()
        self.sdk = sdk

    def compose(self) -> ComposeResult:
        events = "compacts, ends or resumes" if self.sdk else "ends or resumes"
        with Vertical(id="dialog"):
            yield Label(Text(f"When the wheelhouse {events} a session, it tells the session first, so your own "
                             "instructions (CLAUDE.md) can act. It can also do more:"), classes="dialog-prompt")
            for name, text, _ in steps.OFFERED:
                yield Checkbox(Text(text), True, id=f"steps-{name}")
            yield Label(Text(steps.after_note(self.sdk)), classes="dialog-note")
            with Horizontal(classes="buttons"):
                yield Button("OK", variant="primary", id="steps-ok")
                yield Button("Cancel", id="steps-cancel")
            yield Label(Text("Session steps, in the command palette (Ctrl+P), has every switch."), classes="dialog-note")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()   # answered here: not the press it stands in front of
        self.action_answer({name: self.query_one(f"#steps-{name}", Checkbox).value for name, _, _ in steps.OFFERED}
                           if event.button.id == "steps-ok" else None)


class SessionSteps(Dialog):
    """Session steps, from the command palette: each event's announce and add-ons
    (steps.table), one checkbox each; one given by flag or .env shows as fixed, with where
    from, and can't be changed here. Compaction's rows only in SDK mode. Answers the
    switches changed, {(event, switch): on}, or None."""
    ACTION = "session-steps-ok"

    def __init__(self, table: dict):
        super().__init__()
        self.table = table

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text("Session steps: what the wheelhouse tells a session at each event. Announce lets "
                             "your own instructions act; the rest ask for more."), classes="dialog-prompt")
            with VerticalScroll(id="session-steps-rows"):
                for row in self.table["events"]:
                    yield Label(Text(row["title"], style="bold"))
                    for sw in row["switches"]:
                        caption = sw["name"] + (f" (fixed by {sw['fixed']})" if sw["fixed"] else "")
                        yield Checkbox(Text(caption), sw["on"], id=f"step-{row['event']}-{sw['name']}",
                                       disabled=bool(sw["fixed"]))
            yield Label(Text(self.table["note"]), classes="dialog-note")
            with Horizontal(classes="buttons"):
                yield Button("OK", variant="primary", id="session-steps-ok")
                yield Button("Cancel", id="session-steps-cancel")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id != "session-steps-ok":
            self.action_answer(None)
            return
        changed = {}
        for row in self.table["events"]:
            for sw in row["switches"]:
                box = self.query_one(f"#step-{row['event']}-{sw['name']}", Checkbox)
                # before any choice, every switch as shown: the choice is made here, so none
                # turns to its default afterwards (an unattended add-on shows off until then)
                if not sw["fixed"] and (box.value != sw["on"] or not self.table["chosen"]):
                    changed[(row["event"], sw["name"])] = box.value
        self.action_answer(changed)


class ForgetChoice(Dialog):
    """Stop & Forget on a running session: Let it know (the end request, its end steps as
    any session's) or Just stop it (stopped now and its row deleted, nothing sent to it).
    The default, focused for Enter, is to let it know while its prompt cache is warm, and to
    just stop it once cold: its end steps would re-read the whole context, which a session
    used for a quick look isn't worth. Answers "tell", "stop", or None."""
    BINDINGS = [Binding("alt+l", "answer('tell')", show=False), Binding("alt+j", "answer('stop')", show=False)]

    def __init__(self, prompt: str, warm: bool):
        super().__init__()
        self.prompt, self.warm = prompt, warm

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt, classes="dialog-prompt", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Text("Let it know [Alt+L]"), variant="success", id="forget-tell")
                yield Button(Text("Just stop it [Alt+J]"), variant="error", id="forget-stop")
                yield Button(Text("Cancel [Esc]"), id="forget-cancel")

    def on_mount(self) -> None:
        self.set_focus(self.query_one("#forget-tell" if self.warm else "#forget-stop", Button))

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()   # answered here: not the app's Forget too
        self.action_answer({"forget-tell": "tell", "forget-stop": "stop"}.get(event.button.id))


def forget_prompt(name: str, warm: bool, expires: float | None, context: int, queued: int) -> str:
    """ForgetChoice's question: which choice is the default, and why, from the cache's warmth."""
    if warm:
        why = f"Its prompt cache is warm until {transcript_usage.clock(expires)}, so its end steps are cheap: " \
              "let it know (the default)." if expires else "Its prompt cache is warm: let it know (the default)."
    else:
        since = f"cold since {transcript_usage.clock(expires)}" if expires else "cold"
        cost = f": its end steps would re-read ~{transcript_usage.tokens(context)}" if context else ""
        why = f"Its prompt cache is {since}{cost}, so just stop it (the default)."
    lost = f" {queued} queued answer(s) will be discarded." if queued else ""
    return (f"Stop & Forget {name}? Let it know and it does its end steps (memory, handoff) before it stops; "
            f"just stop it and it stops now, told nothing. Its wheelhouse data is deleted either way.{lost}\n\n{why}")


class Confirm(Dialog):
    BINDINGS = [Binding("alt+y", "answer(True)", show=False), Binding("alt+n", "answer(False)", show=False)]
    CANCEL = False   # no ACTION: No has the focus, so a reflex Enter must not confirm

    def __init__(self, prompt: str):
        super().__init__()
        self.prompt = prompt

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt, classes="dialog-prompt", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Text("Yes [Alt+Y]"), variant="error", id="yes")
                yield Button(Text("No [Alt+N]"), id="no")

    def on_mount(self) -> None:
        self.set_focus(self.query_one("#no", Button))   # a reflex Enter must not confirm

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.action_answer(event.button.id == "yes")


class QuitConfirm(Confirm):
    """Quitting asked (WheelhouseApp.action_quit): a Confirm, on No, that Ctrl+Q again answers Yes."""
    BINDINGS = [Binding("ctrl+q", "answer(True)", show=False)]   # a modal screen hides the app's Ctrl+Q


class PromptButton(Button, can_focus=False):
    """A permission dialog's button: never focused, so neither Enter nor Space presses it. A
    click or its Alt key does (PermissionPrompt)."""


PROMPT_DENY = ("Why deny? (optional) The session reads this as your reason, so it can try something else. "
               "Enter or Alt+D denies, Esc goes back.")


class PermissionPrompt(Dialog):
    """The selected session's open permission (#423), the item's title and body, oldest first
    with its place among those open ("1 of 2"). Opened by WheelhouseApp.offer_permission once
    typing has paused, and only while its session is selected. Its keys are deliberate ones:
    Enter and letters never answer it (its buttons take no focus), while a click or Alt+Y
    (Allow), Alt+W (Always allow, only when Claude Code offered a rule) or Alt+D answer it.
    Deny first opens a box for an optional reason, which Enter or Alt+D sends; Esc there goes
    back. Esc, Dismiss or a click outside answers None: hidden until another session is
    selected. A click on its buttons within GRACE of it opening is ignored, as one outside is:
    it was aimed at what was there before. A key bound on the screen beneath and not its own
    (Alt+I, Delete and the like: KEEPS and printable keys stay its own) dismisses it, as Esc
    does, and acts there (WheelhouseApp.prompt_aside). Answers {"decision", "message"}, None, or GONE when the app takes it away (its
    session no longer selected, or the item answered elsewhere or withdrawn)."""
    GONE = "gone"
    # keys it keeps whatever the screen beneath binds: never passed through to act there
    KEEPS = frozenset({"enter", "escape", "tab", "shift+tab", "space", "up", "down", "left", "right",
                       "pageup", "pagedown", "home", "end", "backspace"})
    BINDINGS = [Binding("alt+y", "decide('allow')", show=False), Binding("alt+w", "decide('always')", show=False),
                Binding("alt+d", "decide('deny')", show=False)]
    DEFAULT_CSS = """
    PermissionPrompt #dialog { width: 90; }
    PermissionPrompt #prompt-count { color: #05d9e8; }
    PermissionPrompt #prompt-body { height: auto; max-height: 16; margin: 1 0; }
    PermissionPrompt #prompt-reason { height: auto; display: none; }
    PermissionPrompt #prompt-reason Label { width: 1fr; color: #05d9e8; }
    """

    def __init__(self, sid: str, ref: str, name: str, title: str, body: str, offers_rule: bool,
                 place: int, count: int):
        super().__init__()
        self.sid, self.ref, self.name_, self.title_, self.body = sid, ref, name, title, body
        self.offers_rule, self.place, self.count = offers_rule, place, count

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(f"PERMISSION {self.ref} · {self.name_}", classes="dialog-title", markup=False)
            yield Label(self.counted(), id="prompt-count", markup=False)
            yield Label(self.title_, classes="dialog-prompt", markup=False)
            with VerticalScroll(id="prompt-body"):
                yield Static(RichMarkdown(self.body or ""))
            with Vertical(id="prompt-reason"):
                yield Label(PROMPT_DENY, markup=False)
                yield Input(id="prompt-reason-text", compact=True)
            with Horizontal(classes="buttons"):
                yield PromptButton("Allow  Alt+Y", variant="success", id="prompt-allow")
                if self.offers_rule:
                    yield PromptButton("Always allow  Alt+W", variant="primary", id="prompt-always")
                yield PromptButton("Deny  Alt+D", variant="error", id="prompt-deny")
                yield PromptButton("Dismiss  Esc", id="prompt-dismiss")

    def counted(self) -> str:
        return f"{self.place} of {self.count} open on this session"

    def recount(self, place: int, count: int) -> None:
        """Its place among the session's open permissions, as they change under it."""
        if (place, count) != (self.place, self.count):
            self.place, self.count = place, count
            self.query_one("#prompt-count", Label).update(self.counted())

    def reasoning(self) -> bool:
        return self.query_one("#prompt-reason").display

    def action_decide(self, decision: str) -> None:
        """A deliberate answer. Always only when offered; Deny opens the reason first, and
        once it shows, sends it."""
        if decision == "always" and not self.offers_rule:
            self.app.notify("Always allow: Claude Code offered no rule to keep for this one", severity="warning")
        elif decision != "deny":
            self.action_answer({"decision": decision, "message": ""})
        elif self.reasoning():
            text = self.query_one("#prompt-reason-text", Input).value.strip()
            self.action_answer({"decision": "deny", "message": emoji.convert(text)})
        else:
            self.query_one("#prompt-reason").display = True
            self.set_focus(self.query_one("#prompt-reason-text", Input))

    def action_cancel(self) -> None:
        """Esc: back from Deny's reason, else dismissed."""
        if self.reasoning():
            self.query_one("#prompt-reason").display = False
            self.query_one("#prompt-reason-text", Input).value = ""
            self.set_focus(None)
            return
        super().action_cancel()

    @on(Input.Submitted, "#prompt-reason-text")
    def reason_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_decide("deny")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()   # never the inbox's own permission buttons' handler
        if self.now() - self.opened < self.GRACE:   # a click aimed at what was there before it opened
            return
        if event.button.id == "prompt-dismiss":
            self.action_answer(None)
        else:
            self.action_decide(event.button.id.removeprefix("prompt-"))


class Reading(Dialog):
    """A dialog's place while the daemon is asked what it shows (WheelhouseApp.open_after_read,
    #391): its title and "reading…", put back by the dialog once the read lands. Esc, Enter or
    a click outside cancels it, and the dialog never opens."""
    RESPONSE = False

    def __init__(self, title: str):
        super().__init__()
        self.title_text = title
        self.when_top: Callable[[], None] | None = None   # its read landed under another screen (open_after_read)

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.title_text, classes="dialog-title", markup=False)
            yield Label(READING_DIALOG, classes="dialog-prompt", markup=False)

    def on_screen_resume(self) -> None:
        super().on_screen_resume()
        if self.when_top is not None:   # the screen over it closed: its dialog now
            then, self.when_top = self.when_top, None
            self.app.call_later(then)


def failure_said(error: Exception) -> tuple[str, str]:
    """A command or read that raised (send_off, read_off), as said: its words and severity."""
    if isinstance(error, (SessionGone, sqlite3.IntegrityError)):
        return "session no longer exists", "warning"
    if isinstance(error, (KeyError, ValueError)):
        return str(error.args[0] if error.args else error), "warning"
    if isinstance(error, Unreachable):   # the daemon: nothing was sent, or the answer lost
        return str(error), "error"
    return f"not done: {error}", "error"


def dropped(app, path: str) -> None:
    """A doc's unsaved edits dropped, and every view of it at once: an editor open on it
    anywhere (Detail's, under full screen) closed, and each viewer shows the file again."""
    app.doc_edits.pop(path, None)
    for editor in [e for screen in app.screen_stack for e in screen.query(DocEditor)]:
        if editor.path == path:
            editor.close()
        else:
            editor.repaint()


class LeaveEdits(Dialog):
    """A doc's unsaved edits about to be left: Esc in its editor, or the selection moving off
    it (WheelhouseApp.leaving). Save them (the default, on Enter), discard them, or keep
    editing (Esc), which for a selection moved goes back to the doc."""
    BINDINGS = [Binding("alt+s", "answer('save')", show=False), Binding("alt+d", "answer('discard')", show=False)]
    ACTION = "save"   # Enter saves: a reflex Enter loses nothing
    CANCEL = "keep"

    def __init__(self, prompt: str = "This doc has unsaved edits.") -> None:
        super().__init__()
        self.prompt = prompt

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt, classes="dialog-prompt", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Text("Save [Alt+S]"), variant="success", id="save")
                yield Button(Text("Discard [Alt+D]"), variant="error", id="discard")
                yield Button(Text("Keep editing [Esc]"), id="keep")

    def on_mount(self) -> None:
        self.set_focus(self.query_one("#save", Button))

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.action_answer(event.button.id)


class SaveTrouble(Dialog):
    """A doc's save that didn't land (WheelhouseApp.save_doc), and what to do: CHOICES, each
    (id, label, key), the last the cancel. No ACTION: Enter presses only the focused button,
    the cancel to begin with, so a reflex Enter neither overwrites nor loses the edits."""
    CHOICES: tuple[tuple[str, str, str | None], ...] = (("cancel", "OK", None),)

    def __init__(self, prompt: str) -> None:
        super().__init__()
        self.prompt = prompt
        self.CANCEL = self.CHOICES[-1][0]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt, classes="dialog-prompt", markup=False)
            with Horizontal(classes="buttons"):
                for i, (choice, label, key) in enumerate(self.CHOICES):
                    last = i == len(self.CHOICES) - 1
                    yield Button(Text(f"{label} [{key or 'Esc'}]"), id=choice,
                                 variant="default" if last else "error" if i == 0 else "primary")

    def on_mount(self) -> None:
        self.set_focus(self.query_one(f"#{self.CANCEL}", Button))

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.action_answer(event.button.id)


class SaveConflict(SaveTrouble):
    """The file changed on disk since the editor read it (409)."""
    BINDINGS = [Binding("alt+o", "answer('overwrite')", show=False), Binding("alt+r", "answer('reload')", show=False)]
    CHOICES = (("overwrite", "Overwrite", "Alt+O"), ("reload", "Reload", "Alt+R"), ("cancel", "Cancel", None))


class SaveGone(SaveTrouble):
    """The file gone from disk since the editor read it (404)."""
    BINDINGS = [Binding("alt+w", "answer('anew')", show=False)]
    CHOICES = (("anew", "Write it anew", "Alt+W"), ("cancel", "Cancel", None))


class SaveFailed(SaveTrouble):
    """A save refused: the path outside what may be written, or the filesystem refusing it."""


class SessionMenu(Dialog):
    """A right-click on a session in the session list (#125): its buttons as a menu at the
    session's row, as the buttons under the list show them for it: captioned, greyed (off, or
    busy) and shown as they are, repainted with them each refresh (paint). The answer is the
    button's id, pressed there by the app (session_menu). Up and Down, as Tab and Shift+Tab,
    go round the ones that apply; Esc or a click outside closes it (#81).

    It opens below the row, at the pointer's column, or above the row where there isn't the
    room below (#137): at is the row's line, the menu's margin the line below it, and
    constrain's inflect flips it about that, its bottom on the row's top. Its CSS is the app's
    (SessionMenu in WheelhouseApp.CSS): a DEFAULT_CSS loses to the app's Dialog and #dialog."""
    BINDINGS = [Binding("down", "app.focus_next", show=False), Binding("up", "app.focus_previous", show=False)]

    def __init__(self, sid: str, title: str, buttons: list[tuple[str, str, bool, bool]], at: Offset) -> None:
        super().__init__()
        self.sid, self.heading, self.buttons, self.at = sid, title, buttons, at

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(Text(self.heading), classes="dialog-title")
            for id_, caption, disabled, shown in self.buttons:
                button = BusyButton(caption, id=f"menu-{id_}", compact=True, tooltip=self.tip(id_))
                look(button, caption, disabled)
                button.display = shown
                yield button

    def on_mount(self) -> None:
        # before it's drawn: below the row (its margin), else above it (inflect), and across inside the screen
        self.query_one("#dialog").styles.offset = (self.at.x, self.at.y)
        self.focus_first()

    @staticmethod
    def tip(id_: str) -> str:
        return BUTTONS[id_]

    def focus_first(self, at: int = 0) -> None:
        """The first that applies from the at'th button on, else the last before it: the
        first as the menu opens, a neighbour as the one focused goes off (#128), not the top."""
        menu = list(self.query(Button))
        after = [b for b in menu[at:] if usable(b)]
        if enabled := after or [b for b in reversed(menu[:at]) if usable(b)]:
            self.set_focus(enabled[0])

    def paint(self, buttons: list[tuple[str, str, bool, bool]]) -> None:
        """The session's buttons as they are now (lifecycle_buttons and controls)."""
        self.buttons = buttons
        menu, was = list(self.query(Button)), self.focused
        for id_, caption, disabled, shown in buttons:
            show_button(self, f"menu-{id_}", caption, disabled, shown)
        if was in menu and not usable(was):   # Textual's own refocus goes to the top
            self.focus_first(menu.index(was))
        elif self.focused is None:
            self.focus_first()

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.action_answer(event.button.id.removeprefix("menu-"))


class PaneMenu(SessionMenu):
    """A right-click on a row of a module's pane (api.Menu, #138): its entries as a session's
    menu shows its buttons, opening below the row, at the pointer's column, or above it where
    there's no room below: at is the row's line, the menu's margin the line below it, and
    constrain's inflect flips it about that (PaneMenu in WheelhouseApp.CSS, as #137 places a
    session's). The answer is the entry's id."""

    def __init__(self, menu: api.Menu, at: Offset) -> None:
        super().__init__("", menu.title, [(id_, caption, disabled, True) for id_, caption, disabled, _ in menu.entries], at)
        self.tips = {id_: tip for id_, _, _, tip in menu.entries}

    def tip(self, id_: str) -> str:
        return self.tips[id_]


class Choice(Dialog):
    """A pending request: cancel it or leave it be. Never forced: Interrupt aborts it (#249, Q245)."""
    BINDINGS = [Binding("alt+c", "answer('cancel')", show=False)]
    CANCEL = "leave"

    def __init__(self, prompt: str):
        super().__init__()
        self.prompt = prompt

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt, classes="dialog-prompt", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Text("Cancel request [Alt+C]"), variant="success", id="cancel")
                yield Button(Text("Leave it [Esc]"), id="leave")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.action_answer(event.button.id)


class RelaunchChoice(Dialog):
    """Relaunch of a big session: compact first, relaunch now, or neither."""
    BINDINGS = [Binding("alt+c", "answer('compact')", show=False), Binding("alt+r", "answer('now')", show=False)]

    def __init__(self, prompt: str):
        super().__init__()
        self.prompt = prompt

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label(self.prompt, classes="dialog-prompt", markup=False)
            with Horizontal(classes="buttons"):
                # ids of its own: the app's host buttons (#compact) answer a press that bubbles up
                yield Button(Text("Compact first [Alt+C]"), variant="success", id="relaunch-compact")
                yield Button(Text("Relaunch now [Alt+R]"), variant="error", id="relaunch-now")
                yield Button(Text("Cancel [Esc]"), id="relaunch-cancel")

    def on_mount(self) -> None:
        self.set_focus(self.query_one("#relaunch-cancel", Button))   # a reflex Enter must not relaunch

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()   # answered here: not the app's too
        self.action_answer({"relaunch-compact": "compact", "relaunch-now": "now"}.get(event.button.id))


INVITE = next(d for d in whatsnew.DIALOGS if d.id == "invite")
INVITE_HINT = f"Later offers it again at the next start. After Never, {tutorial.AGAIN[0].lower()}{tutorial.AGAIN[1:]}."
UPGRADE_HINT = ("A few lines beside each pane, and no demo session. Later keeps it in the title bar (Alt+T) and offers it "
                "again at the next start; Never skips these, so only what comes later is offered.")


def upgrade_text(found) -> str:
    """The invite's line for an upgrader's top-up: what's new, and in how many places."""
    tipped = [f for f in found if f.where != whatsnew.ADVANCED]
    places = len({f.where for f in tipped})
    return (f"Updated to {whatsnew.running_version()}: {len(tipped)} new thing{'s' * (len(tipped) != 1)} in "
            f"{places} place{'s' * (places != 1)}.")


class TourInvite(Dialog):
    """The tour's invite (.plan/tutorial-overhaul.md), centred: Start (Enter) takes it, Never (Alt+N)
    turns it off for good, and Later (Alt+L, Esc, or a click outside, which a misclick mustn't
    cost the tour) leaves it to be offered again at the next start. Given `text`, an
    upgrader's top-up (tour.TOPUP) instead, the same three answers."""
    BINDINGS = [Binding("alt+l", "answer('later')", show=False), Binding("alt+n", "answer('never')", show=False)]
    ACTION = "invite-start"
    CANCEL = "later"

    def __init__(self, text: str | None = None) -> None:
        super().__init__()
        self.text, self.hint = (text, UPGRADE_HINT) if text else (INVITE.text, INVITE_HINT)

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="invite"):
            yield Label(INVITE.title, classes="dialog-title")
            yield Label(self.text, classes="dialog-prompt", id="invite-text", markup=False)
            yield Label(self.hint, classes="dialog-prompt", id="invite-hint", markup=False)
            with Horizontal(classes="buttons", id="invite-buttons"):
                # ids of its own: the app's buttons answer a press that bubbles up
                yield Button(Text("Start [Enter]"), variant="success", id="invite-start")
                yield Button(Text("Later [Alt+L]"), id="invite-later")
                yield Button(Text("Never [Alt+N]"), id="invite-never")

    STACK_BELOW = 60   # columns: on a screen narrower, the buttons stack, so they stay inside the box

    def on_mount(self) -> None:
        super().on_mount()
        self.set_focus(self.query_one("#invite-start", Button))
        self.stack()

    def on_resize(self) -> None:
        self.stack()

    def stack(self) -> None:
        self.query_one("#invite-buttons").set_class(self.size.width < self.STACK_BELOW, "stacked")

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_answer(event.button.id.removeprefix("invite-"))


# the steps whose action button picks a row of the demo's in the inbox, by its ref's kind
TOUR_PICKS = {"inbox": "Q", "decision": "D", "docs": "M", "conversation": ""}
ESC_ENDS = "Esc, then Enter, ends the tour at any time."   # the principles' last line (Doug, #101 4; #174)


class LeaveTour(Dialog):
    """Esc on the tour (Doug, #174): asked first, so an Esc meant for something else (a doc's
    editor, say) never ends it. Enter leaves; Esc, or a click outside, stays."""
    ACTION = "leave-tour"
    CANCEL = False

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Leave the tutorial? It ends for good.", classes="dialog-prompt", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Text("Leave [Enter]"), variant="error", id="leave-tour")
                yield Button(Text("Stay [Esc]"), id="stay-tour")

    def on_mount(self) -> None:
        super().on_mount()
        self.set_focus(self.query_one("#leave-tour", Button))

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.action_answer(event.button.id == "leave-tour")


class TourStop(Dialog):
    """A centred dialog of the tour's (the principles): Next (Enter) moves on, Esc asks whether
    to end the tour (LeaveTour). A click outside does neither."""
    ACTION = "tour-stop-next"
    CANCEL = "pause"

    def __init__(self, title: str, text: str) -> None:
        super().__init__()
        self.heading, self.text = title, text

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="invite"):
            yield Label(self.heading, classes="dialog-title", markup=False)
            yield Label(Text(self.text), classes="dialog-prompt", id="tour-stop-text")
            yield Label(ESC_ENDS, classes="dialog-prompt", id="tour-stop-esc")   # its own paragraph
            with Horizontal(classes="buttons"):
                yield Button(Text("Next [Enter]"), variant="success", id="tour-stop-next")

    def on_mount(self) -> None:
        super().on_mount()
        self.set_focus(self.query_one("#tour-stop-next", Button))

    def on_click(self, event: events.Click) -> None:
        """A click outside the box does nothing: only Esc ends the tour. Dialog's own handler,
        which Textual would run after this one, is skipped (prevent_default)."""
        if event.widget is self:
            event.stop()
            event.prevent_default()

    @on(Button.Pressed, "#tour-stop-next")
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_answer("next")


class TourNotes(Dialog):
    """The tour's last dialog: this release's notes (whatsnew.this_release), then a line
    saying Alt+N starts a session of the person's own. Esc, Enter, Close or a click outside
    closes it; Alt+N closes it and opens New session."""
    RESPONSE = False
    CANCEL = "close"
    BINDINGS = [Binding("alt+n", "answer('new')", show=False)]

    def __init__(self, text: str, notes: str) -> None:
        super().__init__()
        self.text, self.notes = text, notes

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="invite tour-notes"):
            yield Label("RELEASE NOTES", classes="dialog-title")
            with VerticalScroll(id="tour-notes-scroll"):
                yield Static(RichMarkdown(self.notes), id="tour-notes")
            yield Label(self.text, classes="dialog-prompt", id="tour-notes-text", markup=False)
            with Horizontal(classes="buttons"):
                yield Button(Text("Close [Enter]"), variant="success", id="tour-notes-close")

    def on_mount(self) -> None:
        super().on_mount()
        self.set_focus(self.query_one("#tour-notes-close", Button))

    @on(Button.Pressed, "#tour-notes-close")
    def pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_answer("close")


HELPER_PRIVACY = ("Answers come from Haiku on your own Claude Code login. Your questions, the wheelhouse's help and the "
                  "source it reads leave this machine; your sessions, items and transcripts don't.")
HELPER_FULL = "This chat is long, and a long chat costs more per question: New chat (Alt+N) starts afresh."


class HelperDrawer(Dialog):
    """Alt+Q: the helper chat (helper.py, .plan/helper-chat.md), a drawer down the right-hand
    side, the screen behind showing through. The chat is the app's (WheelhouseApp.helper_log),
    so Esc, Alt+Q or a click outside closes the drawer and the next Alt+Q finds it as it was,
    an answer still coming included. Enter asks; Alt+N starts a new chat."""
    ACTION = "helper-ask"
    BINDINGS = [Binding("alt+q", "close_helper", show=False), Binding("alt+n", "new_chat", show=False)]

    def compose(self) -> ComposeResult:
        with Vertical(id="helper"):
            yield Label("ASK THE WHEELHOUSE", classes="dialog-title")
            yield VerticalScroll(id="helper-chat")
            yield Static("", id="helper-status")
            yield Input(placeholder="How do I...?", id="helper-question")
            with Horizontal(classes="buttons"):
                yield Button(Text("Ask [Enter]"), variant="success", id="helper-ask")
                yield Button(Text("New chat [Alt+N]"), id="helper-new")

    def on_mount(self) -> None:
        super().on_mount()
        self.paint()
        self.set_focus(self.query_one("#helper-question", Input))

    def paint(self, last_only: bool = False) -> None:
        """The chat as the app holds it, or just its last entry (a piece of an answer)."""
        chat = self.query_one("#helper-chat", VerticalScroll)
        log = self.app.helper_log or [{"who": "note", "text": HELPER_PRIVACY}]
        shown = chat.query(Static)
        if last_only and len(shown) == len(log):
            shown.last().update(helper_text(log[-1]))
        else:
            shown.remove()
            chat.mount_all([Static(helper_text(entry), classes=f"helper-{entry['who']}") for entry in log])
        self.query_one("#helper-status", Static).update(self.app.helper_status())
        chat.scroll_end(animate=False)

    def action_close_helper(self) -> None:
        self.action_cancel()

    def action_new_chat(self) -> None:
        self.app.new_helper_chat()
        self.paint()
        self.set_focus(self.query_one("#helper-question", Input))

    @on(Button.Pressed, "#helper-ask")
    def pressed_ask(self, event: Button.Pressed) -> None:
        event.stop()
        box = self.query_one("#helper-question", Input)
        if self.app.ask_helper(box.value):
            box.value = ""
            self.paint()
        box.focus()

    @on(Button.Pressed, "#helper-new")
    def pressed_new(self, event: Button.Pressed) -> None:
        event.stop()
        self.action_new_chat()


def helper_text(entry: dict) -> Text | RichMarkdown:
    """A helper chat entry as the drawer shows it: the person's question, the answer as
    Markdown (keys in bold), an error or a note."""
    who, text = entry["who"], entry["text"]
    if who == "you":
        return Text(f"› {text}", style=f"bold {VOICE['you']}")
    if who == "helper":
        return RichMarkdown(text or "…", style=VOICE["claude"])
    return Text(text, style=VOICE["warn" if who == "error" else "note"])


def key_name(key: str) -> str:
    """A binding's key as the person reads it: Ctrl+S, Shift+Up, Space, ?."""
    names = {"question_mark": "?", "escape": "Esc", "enter": "Enter", "space": "Space", "pageup": "PgUp",
             "pagedown": "PgDn", "@": "Space"}   # ctrl+@: Ctrl+Space, as most terminals send it
    if len(key) == 1 and key.isupper():
        return f"Shift+{key}"
    return "+".join(names.get(part, part.capitalize() if len(part) > 1 else part.upper())
                    for part in key.split("+"))


# what each key does, by its action, for the F1 overlay; every binding must have one
DESCRIBE = {
    "select": "Jump to the line's item, or its session, as an inbox row does (seeing the card marks nothing seen)",
    "app.dismiss_away": "Dismiss the card of what happened while you were away",
    "submit": "Submit what's typed: queued, or sent at once, by the session's mode",
    "app.submit": "Submit what's typed: queued, or sent at once, by the session's mode",
    "submit(True)": ("Send what's typed at once, whatever the mode, leaving the mode and the rest of the queue as they "
                     "are (one not running: Unpark or Relaunch it and send it with the queue, asked first)"),
    "send_session": ("Send the current session's queue (one not running: Unpark or Relaunch it and send, asked first); "
                     "with text in the box, the first press asks whether you meant Ctrl+Enter, and a second sends"),
    "toggle_mode": "Switch the session between Queued and Immediate",
    "recall": ("Take this item's latest queued answer back into the box; with none queued, in the item list, "
               "reopen the highlighted finished item (or every marked one)"),
    "undo": ("Undo the last delete, pin or reopen in the inbox: the rows come back as they stood, an open question "
             "open again (once; a running child Delete left at the top level stays there). In a text box, its own undo"),
    "new_session": "New session",
    "adopt": "Adopt: pick a Claude Code session that isn't in the wheelhouse yet, from those on disk",
    "relaunch_all": ("Relaunch all: every Available session (not running, not parked), and every running one on "
                     "older code (⟳), not compacted first; a mid-turn one as its turn ends"),
    "mcp_servers": ("MCP servers: the session in context's, as its host last saw them, each with a button to sign in "
                    "or reconnect it (a claude.ai connector in every session the wheelhouse hosts); a tab's: /mcp there"),
    "clear_filter": ("Hide a compaction's art over the conversation first, then clear a text selection, then the marks, "
                     "then dismiss the card of what happened while you were away, else show every session's items again"),
    "show_finished(True)": "Show or hide finished items",
    "show_finished(False)": "Show or hide finished items",
    "app.close_question": ("Close the highlighted question or decision, or dismiss a done task or subagent, or a doc "
                           "(or every marked one but the pinned); it never reopens one: Ctrl+R does, and Ctrl+Z "
                           "undoes it. On an open question, a pinned item or one with children it asks first (once "
                           "for marked rows), saying how many are still open or unread, then takes them all but the pinned"),
    "app.toggle_pinned": "Pin the highlighted item (📌), or clear its pin: Ctrl+A and Delete leave a pinned item",
    "help": "This list",
    "helper": ("Ask the wheelhouse: a chat that answers how-to questions about it, from its help and its source "
               "(Haiku, on your Claude Code login). Alt+Q again, or Esc, closes it; the chat is kept until you quit"),
    "close_helper": "Close the helper, keeping the chat",
    "new_chat": "New chat: the helper forgets this one",
    "doc_layout": "With a doc shown: its thread under it (split), or Doc and Thread as tabs (tabbed); kept",
    "open_in_browser": "With a doc shown: open it in the browser, rendered as a web page that follows the file",
    "doc_tab(-1)": "With a doc shown tabbed: the tab before",
    "doc_tab(1)": "With a doc shown tabbed: the tab after",
    "tour": ("The tour, while the title bar's badge shows: resume a tour quit in the middle where it was, or take what's new "
             "(Alt+T, or a click on the badge)"),
    "quit": "Quit the wheelhouse (sessions carry on without it): asked first, on No; Ctrl+Q again quits",
    "toggle_mark": "Mark or unmark the highlighted row",
    "app.mark_finished": "Mark every finished (dimmed) row shown but the pinned, for Delete to clear them together",
    "app.delete_completed": ("Delete every completed item in the inbox (done, answered, seen, merged), those hidden after "
                             "a while included, but the pinned, at once with no question: Ctrl+Z brings them all back. "
                             "One with a child still under way is kept"),
    "extend(-1)": "Extend the marks up",
    "extend(1)": "Extend the marks down",
    "select_all": "Select all of it, to copy",
    "page(-1)": "Scroll the conversation (or the thread) up a page",
    "page(1)": "Scroll it down a page",
    "choose(-1)": "While an emoji code is typed, choose the suggestion before (Tab or Enter takes it); else up a line",
    "choose(1)": "While an emoji code is typed, choose the next suggestion; else down a line",
    "leave": "Back to the inbox; with the doc's editor open, close it first",
    "render_edits": "Show the edits rendered in the doc above; in Immediate mode, save them too",
    "save_doc": "Save the doc to its file; never sends the session's queue",
    "close_editor": "Close the editor, asking first with unsaved edits: Save, Discard or Keep editing",
    "app.press('rename')": "Rename the highlighted session",
    "app.press('relaunch')": "Relaunch it, or Unpark a parked one",
    "app.press('park')": "Park it, or Unpark a parked one",
    "app.press('end')": "Forget it (Stop & Forget while it's running)",
    "app.press('fork')": "Fork it: a new session carrying on from its conversation",
    "press('interrupt')": "Interrupt the session's current turn",
    "press('compact')": "Compact the session",
    "press('shell')": "Shell: a quick shell in a new terminal tab, in the session's directory (home with none)",
    "press('model')": "Model: change the model of a session run in the wheelhouse (its cache goes)",
    "effort(-1)": "A lower effort, applied live",
    "effort(1)": "A higher effort, applied live",
    "effort_end(0)": "The lowest effort",
    "effort_end(-1)": "The highest effort",
    "press": "On the session info's ⓘ, open it; on the charts' - or +, zoom them out or in",
    "press('allow')": "Allow the permission item in context; on the question suggesting Compact, Compact",
    "press('always')": "Always: allow it, and keep the rule; on the question suggesting Compact, Leave it",
    "press('deny')": "Deny it, with an optional reason (Enter denies); on the question suggesting Compact, just compact after",
    "press('compact-then-send')": "On the question suggesting Compact: send the queued answers after, in the same prompt",
    "press('compact-then-park')": "On the question suggesting Compact: park the session after, sending nothing",
    "press('send-all')": "Send all: every running session's queue (a dead or parked one's waits until it's relaunched or unparked)",
    "cursor_up": "Up a row",
    "cursor_down": "Down a row",
    "page_up": "Up a page",
    "page_down": "Down a page",
    "scroll_top": "The first row",
    "scroll_bottom": "The last row",
    "app.focus_next": "The next pane (Tab order below)",
    "app.focus_previous": "The previous pane",
}
# the send bar's buttons and the session area's, by id
BUTTONS = {
    "mode": "Mode (Ctrl+T): the session's send mode, Queued or Immediate",
    "send": "Send (Ctrl+S): send the session's queued answers as one message; its caption counts them",
    "send-all": "Send all (Alt+Shift+A), above the footer: send every running session's queue; a dead or parked one's waits until it's relaunched or unparked",
    "allow": "Allow (Alt+Y; over the answer box, on a permission item): let the tool call run, at once",
    "always": "Always (Alt+W): allow it, and keep the rule Claude Code suggests",
    "deny": ("Deny (Alt+D): refuse it, with a reason if you like: typed in the line that opens, the session reads "
             "it as why, so it can try something else. Enter denies, Esc goes back"),
    "compact-now": ("Compact (Alt+Y, over the answer box, on the question suggesting it): compact the session, with the "
                    "instructions typed in the box if any, else it's asked what to keep; then as chosen beside it: "
                    "Alt+D just compact, Alt+E send the queued answers in the same prompt, Alt+X park it at once"),
    "keep-waiting": ("Keep waiting (Alt+Y, on the question asking whether to wait for a compaction's notes): "
                     "the session carries on writing them, and you're asked again if it is still going in 2 minutes"),
    "abort-compaction": ("Abort (Alt+D, on the same question): interrupt the notes turn and cancel the compaction; "
                         "nothing is compacted, and queued messages stay queued"),
    "leave-it": "Leave it (Alt+W): close the question; it isn't asked again until the context has been under 200k and passes it again",
    "interrupt": "Interrupt (Alt+I): stop the session's current turn, like Esc in Claude Code",
    "compact": ("Compact (Alt+C): compact the session with instructions of your own, or with what it says to keep; "
                "then just that, its queued answers sent in the same prompt (the default), or parked at once"),
    "shell": ("Shell (Alt+H, from anywhere): a quick shell in a new terminal tab, in the session in context's "
              "directory (where it works now), or home with none; exit or Ctrl+D closes it"),
    "run-command": ("Run (on a command a session suggested): opens it in a box you can edit, with whether its output "
                    "goes back to the session; Run there (Ctrl+Enter) runs it in a new terminal tab in the session's "
                    "directory, the output queued or sent by the session's mode, and with the output ticked, Run, "
                    "send now (Alt+S) sends it at once. Disabled while it runs; back if the run fails"),
    "handover": ("Handover to Claude Code in a shell (in the session list's right-click menu only, no key): open a "
                 "session run in the wheelhouse in a real Claude Code tab; it comes back when you /exit"),
    "model": "Model (Alt+M): change the model a session run in the wheelhouse runs on, live; its prompt cache goes with the old one",
    "relaunch": ("Relaunch / Unpark (Alt+L in the session list): start the session again where it left off, stopping it "
                 "first if it's running (asked only if it's mid-turn); on a parked one, Unpark (Alt+P too)"),
    "rename": "Rename (Alt+R in the session list): the session's name in the wheelhouse",
    "fork": ("Fork (Alt+K in the session list): a new session, \"<name> (fork)\", carrying on from this one's "
             "conversation so far, which carries on too. Ticked items move to it; in a linked git worktree, it "
             "works in a new one on a new branch from the last commit (uncommitted changes stay behind), or this one"),
    "park": ("Park (Alt+P in the session list): a running session writes its handoff notes into its items, then stops; "
             "it stays, dimmed, at the foot of the list, its items off the inbox, until Unpark. Off while it's "
             f"asked; on again after {BUSY_FOR} s, pressed again to cancel it"),
    "end": ("Stop & Forget, or Forget (Delete or Backspace in the session list): a running session asks first, "
            "Let it know (Alt+L: it does its own end steps, then stops) or Just stop it (Alt+J: stopped now, told nothing), "
            "the first by default while its prompt cache is warm, the second once cold, as its end steps would "
            "re-read its whole context; its wheelhouse data is deleted either way, queued answers with it. One not "
            "running is deleted at once, once you confirm. Adopt brings a forgotten one back. Off while it's asked; "
            f"on again after {BUSY_FOR} s, pressed again to cancel it"),
}
# keys for the buttons that have no other: each presses its button on the screen in front,
# from a text box too, so each has a modifier (#189). Alt and a digit can't stand in for
# Claude Code's 1 to 3 (Textual reads Esc 1 as ¡, Esc 3 as £), so the permission answers
# are Alt+Y (yes), Alt+W (always) and Alt+D (deny)
BUTTON_KEYS = [
    Binding("alt+i", "press('interrupt')", "Interrupt", show=False),
    Binding("alt+c", "press('compact')", "Compact", show=False),
    Binding("alt+h", "press('shell')", "Shell", show=False),
    Binding("alt+m", "press('model')", "Model", show=False),
    Binding("alt+y", "press('allow')", "Allow", show=False),
    Binding("alt+w", "press('always')", "Always", show=False),
    Binding("alt+d", "press('deny')", "Deny", show=False),
    Binding("alt+e", "press('compact-then-send')", "Then send the queued answers", show=False),
    Binding("alt+x", "press('compact-then-park')", "Then park it", show=False),
    Binding("alt+shift+a", "press('send-all')", "Send all", show=False),
]
# the permission keys, Alt+Y, Alt+W and Alt+D, on the question suggesting Compact: Compact,
# Leave it and the first then-choice; Alt+E and Alt+X (BUTTON_KEYS) the other two
NUDGE_KEYS = {"allow": "compact-now", "always": "leave-it", "deny": "compact-then-compact"}
# and on the question whether to wait for a compaction's notes (#244): Keep waiting and Abort
WAIT_KEYS = {"allow": "keep-waiting", "deny": "abort-compaction"}
# for the F1 overlay, keys bound elsewhere: Tab and Shift+Tab are every screen's own
# (app.focus_next, which is cycle_focus), the lists' cursor keys DataTable's
TAB_KEYS = [Binding("tab", "app.focus_next"), Binding("shift+tab", "app.focus_previous")]
LIST_KEYS = [Binding(key, action) for key, action in (
    ("up", "cursor_up"), ("down", "cursor_down"), ("pageup", "page_up"), ("pagedown", "page_down"),
    ("ctrl+home", "scroll_top"), ("ctrl+end", "scroll_bottom"))]
SLIDER_TAB = "effort slider (while it shows) and its "   # SDK mode's alone (keys_help)
TABS = ("Tab goes round the session list, the card of what happened while you were away while it shows, the items, the answer box, a tour box's Next while one shows, then "
        "every button shown, in reading "
        "order, then the stats pane's {slider}zoom's - and + and its session info ⓘ (with a session selected; "
        "Enter or Space presses the one with the focus), "
        "and Shift+Tab back. A click in the conversation puts focus in the answer box, and Ctrl+Enter "
        "leaves it there; PgUp and PgDn in the box scroll the conversation. A click on a button leaves focus "
        "where it was, and each has a key. An item opened full screen goes the same way: its answer box, then "
        "its buttons; a click in its thread puts focus in the box, where PgUp and PgDn scroll the thread. A doc "
        "shown in the inbox takes the answer box's place, and a click on it focuses it: Up, Down, PgUp, PgDn, "
        "Home and End scroll it. A "
        "focused button that is disabled or hidden (Send, once sent) gives focus to the answer box. Send from a "
        "list leaves focus in the list.")
SEND_RULES = (
    "**Queued** (the default): Ctrl+Enter holds each answer until Ctrl+S (or Send) sends the "
    "session's queue as one message, so related answers arrive together; ✉ counts what's queued. "
    "A session not running: Ctrl+S or Alt+S asks to Unpark (a parked one) or Relaunch it and send, its queue "
    "and the box's answer its first prompt; Send all leaves its queue. "
    "Ctrl+S with text in the box first asks \"Did you mean Ctrl+Enter?\": a second Ctrl+S within a few "
    "seconds, the text unchanged, sends the queue. "
    "Alt+S sends just the answer in the box at once, leaving the queue and the mode as they are. "
    "**Immediate**: Ctrl+Enter (or Alt+S) sends at once. Ctrl+T switches the session's mode; Ctrl+R takes a "
    "queued answer back to edit.")
MOUSE = ("Click selects a row; in the session list, a click on the selected session or the list's title "
         "past its columns unselects it, for all sessions' items, as Esc does. A click on a column header sorts by it. Ctrl+click marks rows and Shift+click a range (Windows Terminal may "
         "keep Shift+click for itself: Ctrl+Space and Shift+Up/Down do the same), and Ctrl+A every finished row; then Delete or "
         "Backspace closes them together, the highlight going to the row above the topmost one taken, "
         "and Ctrl+R reopens the finished ones (Ctrl+Z undoes either). An item with children (its subagents and docs, under it) has a - at the "
         "right-hand end of its row: a click there hides them, and the + it becomes shows them again. "
         "A click on a doc opens its editor below it there, as a click on it moves it while it's open. "
         "A click on a line of the card of what happened while you were away jumps to it, and its ✕ "
         "dismisses it. "
         "A click on a row's first column pins it (📌) or clears its pin, as Alt+P does. "
         "A click on an emoji suggestion under the answer box takes it in place of the code typed. "
         "A click on the 🔍 at the inbox's top right opens its search, as typing in the inbox does. "
         "A click on the ✕ at the top right of a compaction's art hides it until the next compaction, as Esc does. "
         "A click on an item's id in Detail (a doc, a conversation, a thread) goes to that item of the same session. "
         "A click on the ⓘ at the stats pane's top right opens the selected session's info: its id (C copies it), "
         "user and machine, directory, branch, model, mode, start, transcript and its MCP server, flagged when stale. "
         "Double-click selects a word, but on what Detail shows (an item, a doc) it opens it full screen, as Enter on its "
         "inbox row does, and on a full-screen item's thread or doc it goes back, as Esc does. Right-click on a session in the session list selects it and opens a menu of its buttons; "
         "elsewhere right-click copies the selection, or with none pastes into the answer box, as a terminal does. "
         "Drag the lines between the panes to resize them (they light up under the pointer); the sizes are "
         "kept for next time, and a double-click on a line puts its default back. Drag a pane by its title onto another to swap "
         "the two (Esc cancels); Reset layout, in the command palette (Ctrl+P), puts every pane and line back; "
         "Session steps there has what the wheelhouse tells a session at each event.")
TOUR_HELP = ("Esc ends the tour at any time, once you confirm, from any of its boxes or the New session it opens. While the title bar "
             "shows a badge, Alt+T, or a click on it, resumes a tour the wheelhouse quit in the middle of, or offers "
             "what's new since you last looked: a top-up showing only the new tips, pane by pane, with no demo session, "
             "then the release notes. {again} at the next start.")
SEARCH = ("Any character typed in the item list (no modifier) opens the inbox's search with it typed, as the 🔍 at "
          "the inbox's top right does: the selected session's items, or every session's with none selected, matched "
          "on id and title as you type. Up and Down move the highlight, Enter or a click goes to the item; Tab reaches "
          "Show hidden (Space flips it), which takes in the items off the inbox too. Esc closes it, back to the inbox.")
DIALOGS = ("Esc, or a click outside the box, cancels a dialog (not the tutorial offer, which is all but outside). Enter presses the focused button; with focus on a "
           "one-line box or a checkbox, or nothing, it takes the dialog's one action (Launch, Rename, Fork, Park and "
           "the like), but in a list, a set of choices or a multi-line box it does what it does there. A dialog of "
           "several choices answers Enter only on the focused button. Tab and Shift+Tab go round its boxes and buttons. "
           "In the session info (the stats pane's ⓘ), C copies the session id.")
# the SDK-only buttons' keys, and those buttons, which the F1 overlay leaves out unless SDK
# mode is on (features.py, EXPERIMENTAL: the author's alone until Anthropic's terms are
# confirmed) or the screen shows them (a host's session, which runs on with it off). Out of
# it, a key of one that doesn't show says it doesn't apply, as any other button's does
SDK_BUTTONS = ("interrupt", "compact", "handover", "model", "allow", "always", "deny", "compact-now", "leave-it",
               "compact-then-send", "compact-then-park", "keep-waiting", "abort-compaction")
SDK_WHOSE = (", Model on one run in the wheelhouse; then Mode, Send on one that isn't dead, "
             "and on one run in the wheelhouse Interrupt and Compact (and Handover in its menu). Its effort is the slider at the top of "
             "the stats pane.")
HOSTED_WHOSE = ("; then Mode, Send on one that isn't dead, and on one run in the wheelhouse Interrupt and "
                "Compact (and Handover in its menu).")   # SDK mode off, with a host's session in context (SDK_WHOSE without Model or the slider)
WHOSE = ("The buttons under the session list act on the session highlighted there, and only those that "
         "apply show: Rename on a running one, Relaunch (Unpark on a parked one), Forget (Stop & Forget "
         "on a running one) and Fork on any, and Park on one that isn't parked{sdk} Hover over one for what it does, and its "
         "key is in brackets below. New, Adopt and Relaunch all are keys in the footer. An item "
         "opened full screen has Mode, Send and the rest in its bar, for its own session. Ctrl+S and Ctrl+T "
         "act on the same session: highlighting an item highlights its session there. Shell shows always, and "
         "with none selected opens in your home directory.")


def showing(button) -> bool:
    """Whether a button shows: it, and what it sits in (a then-choice: its set and its row)."""
    return bool(button and all(w.display for w in (button, *button.ancestors[:3 if isinstance(button, RadioButton) else 1])))


def keys_help(sdk: bool = False, shown=(), panes=()) -> str:
    """The F1 overlay: every key, from the bindings themselves, and every button. Those of SDK
    mode (SDK_BUTTONS, the effort slider) only with it on (sdk), or those of SDK_BUTTONS the
    screen shows (shown: a host's session's, which run on with it off). panes: the modules'
    widgets, each with a section of its keys if it names one (api.py, KEYS_HELP)."""
    everywhere = [b for b in WheelhouseApp.BINDINGS if b not in BUTTON_KEYS]
    offered = set(SDK_BUTTONS) if sdk else set(shown)
    hidden_keys = {f"press('{b}')" for b in SDK_BUTTONS if b not in offered}
    button_keys = [b for b in BUTTON_KEYS if b.action not in hidden_keys]
    sections = [("Everywhere", everywhere), ("The buttons", button_keys),
                ("Moving between panes", TAB_KEYS), ("Either list", LIST_KEYS),
                ("The session list", SessionList.BINDINGS),
                ("The item list", ItemList.BINDINGS),
                ("The card of what happened while you were away", AwayCard.BINDINGS),
                ("An answer box", Compose.BINDINGS), ("The conversation pane", Transcript.BINDINGS),
                ("An item opened full screen", ThreadView.BINDINGS),
                ("A doc opened full screen", DocView.BINDINGS),
                ("A doc's editor", DocEditor.BINDINGS),
                ("The helper (Alt+Q)", HelperDrawer.BINDINGS),
                *[(w.KEYS_HELP[0], w.BINDINGS) for w in panes
                  if (keys := getattr(w, "KEYS_HELP", None)) and (sdk or not keys[1])]]
    # a module's pane says what its own keys do: core's DESCRIBE can't know them (#154)
    described = {**{b.action: b.description for w in panes for b in getattr(w, "BINDINGS", [])}, **DESCRIBE}
    out = ["# Keys"]
    for title, bindings in sections:
        out.append(f"## {title}")
        actions: dict[str, list[str]] = {}
        for b in bindings:
            keys = actions.setdefault(b.action, [])
            if key_name(b.key) not in keys:   # Ctrl+Space, bound as both ctrl+space and ctrl+@
                keys.append(key_name(b.key))
        # dict.fromkeys: one line for a key bound twice, as Alt+V is (its footer label changes)
        out += dict.fromkeys(f"- **{' or '.join(keys)}**: {described[action]}" for action, keys in actions.items())
    whose = WHOSE.format(sdk=SDK_WHOSE if sdk else HOSTED_WHOSE if offered & {"interrupt", "compact", "handover"}
                         else "; then Mode, and Send on one that isn't dead.")
    buttons = [text for id_, text in BUTTONS.items() if id_ not in SDK_BUTTONS or id_ in offered]
    out += ["## Tab order", TABS.format(slider=SLIDER_TAB if sdk else ""), "## Mouse", MOUSE, "## Buttons", whose,
            *[f"- {text}" for text in buttons],
            "## Searching the inbox", SEARCH, "## Sending", SEND_RULES, "## Dialogs", DIALOGS,
            "## Tour", TOUR_HELP.format(again=tutorial.AGAIN),
            "Esc, Enter, F1 or a click outside closes this list."]
    return "\n\n".join(out)


class KeysHelp(Dialog):
    """F1: every key and button, and how sending works. shown: the SDK_BUTTONS the screen
    behind it shows (keys_help)."""
    BINDINGS = [Binding("f1", "answer", show=False)]
    RESPONSE = False

    def __init__(self, shown=()):
        super().__init__()
        self.shown = shown

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="keys-dialog"):
            yield Static(RichMarkdown(keys_help(self.app.client.sdk, self.shown, self.app.panes)), id="keys")



class AltKeysDriver(LinuxDriver):
    """Textual's terminal driver, asking for the kitty keyboard protocol's first flag alone (#374).
    Textual asks for 25 (disambiguate, all keys as escapes, their text), and Windows Terminal 1.25
    honours it: Alt+S comes as s with its text, which Textual reads as a bare s, so every Alt
    binding typed the letter. With flag 1 Alt+S comes as alt+s and Ctrl+Enter as ctrl+enter."""

    TEXTUAL_FLAGS = "\x1b[>25u"
    FLAGS = "\x1b[>1u"

    def write(self, data: str) -> None:
        super().write(self.FLAGS if data == self.TEXTUAL_FLAGS else data)


class WheelhouseApp(App):
    SPARES = (NewSession,)   # dialogs of no arguments kept built ahead of their key (spare, #385)
    STOCK_AFTER = 0.3   # seconds without input before a spare is built (stock_when_idle)
    CSS = f"""
    Screen {{ background: #0a0a12; }}
    /* every dialog over the screen it was opened on, which shows through, and centred. After
       Screen, which matches a dialog too: its opaque background blanked the screen behind */
    Dialog {{ align: center middle; background: #0a0a12 60%; }}
    /* a session's menu at its row (#137): below it, or flipped above it where it won't fit */
    SessionMenu {{ align: left top; }}
    SessionMenu #dialog {{ width: auto; min-width: 18; padding: 0 1; margin: 1 0 0 0;
                          constrain: inside inflect; }}
    SessionMenu #dialog Button {{ width: 100%; }}
    /* a pane's menu at its row (#138): below it, or flipped above it where it won't fit */
    PaneMenu {{ align: left top; }}
    PaneMenu #dialog {{ width: auto; min-width: 18; padding: 0 1; margin: 1 0 0 0; constrain: inside inflect; }}
    PaneMenu #dialog Button {{ width: 100%; }}
    Ask #ask-suggestions {{ height: auto; max-height: 8; margin: 1 0 0 0; }}
    /* the inbox's search (#273): its glass on the pane's top border, its popover over the inbox */
    #search-glass {{ position: absolute; overlay: screen; width: 2; height: 1; }}
    SearchItems {{ align: left top; }}
    SearchItems #dialog {{ padding: 0 1; constrain: inside inside; }}
    SearchItems #search-results {{ height: auto; max-height: 1fr; }}
    SearchItems #search-more {{ color: $text-muted; height: auto; }}
    #title-row {{ height: 1; background: #12122a; }}
    #title {{ width: 1fr; height: 1; background: #12122a; content-align: center middle; }}
    #tour-badge {{ width: auto; height: 1; padding: 0 1; color: #ffd300; display: none; }}
    #main {{ height: 1fr; }}   /* leaves room for the send bar and footer: no screen scroll */
    .panel {{ background: #000000; color: {MATRIX}; border: round #7b61ff; }}
    .panel.-focus-within {{ border: round #ff2a6d; }}   /* mark_panel: not :focus-within, which restyles the whole pane (#366) */
    DataTable {{ background: #000000; color: {MATRIX}; }}
    DataTable > .datatable--header {{ background: #12122a; color: #05d9e8; text-style: bold; }}
    DataTable > .datatable--cursor {{ background: #004466; color: #ffffff; }}   /* deep cyan: clear on black, apart from the marked purple and the grey hover, green and status text readable on it */
    /* the splitters' defaults, and the least each pane keeps when one is dragged (Splitter) */
    /* the columns 45, 45 and the rest (.plan/modules.md); 39 + 12 + 24 + the splitters on 80 */
    /* the least each column and slot keeps with any pane in it: the pane's own (PANE_MINIMUM) adds to it */
    #col-left {{ width: 45; min-width: 12; }}   /* names take the room the other columns leave (name_room) */
    #col-middle {{ width: 45; min-width: 12; }}
    #col-right {{ width: 1fr; min-width: 12; }}
    /* the slots in a column, until lay_columns sizes them by their weights (columns.DEFAULT,
       these shares with every slot shown): about 13, 10 and 12 rows at 40 and 22, 17 and 16
       at 60 (a chart under the gauges from about 50) */
    #slot-left-top {{ height: 1fr; min-height: 3; }}   /* the sessions: 24 rows fit */
    #slot-left-middle {{ height: 30%; min-height: 1; }}   /* on a short terminal the stats give way first, to a row */
    #slot-left-bottom {{ height: 30%; min-height: 3; }}   /* session info */
    #slot-middle-top, #slot-middle-bottom {{ height: 1fr; min-height: 3; }}   /* the inbox and the Decisions, halves as before */
    #slot-middle-middle {{ height: 20%; min-height: 3; }}   /* the PRs, between them (#111) */
    .panel {{ border-title-color: #05d9e8; }}   /* each pane's title, in its top border, its drag handle (Slot) */
    .slot.-swap-target > * {{ outline: round #05d9e8; }}   /* where a pane dragged by its title would go: teal */
    #items {{ height: 1fr; min-height: 3; }}
    /* what happened while the person was away (#223): at most half the inbox, scrolling past it */
    #away-card {{ height: auto; max-height: 50%; border-bottom: solid #7b61ff; }}
    #away-head {{ height: 1; background: #12122a; }}
    #away-title {{ width: 1fr; color: #ffd300; text-style: bold; }}
    #away-close {{ width: 3; content-align: center middle; color: #ff2a6d; }}
    #away {{ height: auto; max-height: 100%; border: none; padding: 0; background: #000000; color: {MATRIX}; }}
    #detail-scroll {{ height: 1fr; min-height: 3; scrollbar-gutter: stable; }}   /* its width the same, scrolling or not */
    #detail-more, #detail-bar {{ height: auto; }}
    #docview-scroll {{ height: 1fr; scrollbar-gutter: stable; }}
    /* a doc's thread under it in Detail (split), its share kept as layout.doc-thread; its tabs (tabbed) */
    #detail-thread-scroll, #docview-thread-scroll {{ height: 35%; min-height: 3; }}
    #detail-thread, #docview-thread {{ background: #000000; color: {MATRIX}; }}
    DocTabs {{ height: 1; background: #12122a; }}
    #docview {{ background: #000000; color: {MATRIX}; }}
    #answer {{ min-height: 3; }}
    DocEditor {{ height: 40%; min-height: 3; background: #000000; color: {MATRIX}; border: round #05d9e8; }}
    DocEditor:focus {{ border: round #ff2a6d; }}
    #detail, #thread {{ background: #000000; color: {MATRIX}; }}
    #answer, #thread-answer, #docview-answer {{ height: 8; background: #000000; color: {MATRIX}; border: round #05d9e8; }}
    #answer:focus, #thread-answer:focus, #docview-answer:focus {{ border: round #ff2a6d; }}
    /* the default cursor is a pale grey cell: a hot block reads as "type here" on black */
    Compose > .text-area--cursor {{ background: #ff2a6d; color: #000000; text-style: bold; }}
    .answer-hint {{ color: #777777; width: 100%; height: auto; }}   /* wraps in a narrow column: every key stays on show */
    #thread-scroll {{ height: 1fr; }}
    #sessions-pane {{ layers: default cells; }}   /* the eyes' windows over the list (RowCells) */
    #session-list {{ height: 1fr; min-height: 5; }}   /* on a short terminal the description gives way first */
    #session-info {{ height: 1fr; min-height: 1; background: #000000; padding: 0 1; }}
    #session-info-text {{ color: #e8e8e8; }}
    #session-info-scroll {{ height: 1fr; }}
    /* the activity's own two rows under the description, always there and never taller, so
       nothing above moves or rewraps as it appears, changes or clears (D81) */
    #session-activity {{ height: 2; overflow: hidden; color: #05d9e8; text-style: italic; }}
    /* three to a row, one row each, a blank row between rows (#62). Only the buttons that
       apply show, and a hidden one leaves no hole: the grid places the shown ones in turn.
       The lifecycle buttons, then the conversation's: Mode across two columns, for its
       longest caption, then Send; Interrupt, Compact and Shell under. All 30% grey with
       white text, a little lighter under the pointer and pressed, OFF when disabled */
    #session-buttons, #conversation-buttons {{ grid-size: 3; grid-columns: 1fr 1fr 1fr; grid-rows: 1;
        grid-gutter: 1 1; height: auto; background: #000000; }}
    #conversation-buttons {{ padding-top: 1; }}   /* padding, not margin: the splitters fit by region */
    #session-info-pane Grid Button {{ width: 1fr; min-width: 0; padding: 0; background: #4d4d4d; color: #ffffff; }}
    #session-info-pane Grid Button:hover {{ background: #5e5e5e; }}
    #session-info-pane Grid Button.-active {{ background: #6e6e6e; }}
    /* every button off, whatever keeps it off (it doesn't apply, nothing to send: #107;
       one under way looks busy instead, #404): dark grey, black text, both at full strength (not Textual's faded
       disabled look, which blends them into what's behind), its tall borders (a dialog's)
       the same grey, so it keeps its size; a one-row (compact) button has none */
    Button:disabled, #session-info-pane Grid Button:disabled {{ background: {OFF}; color: #000000;
        text-opacity: 100%; opacity: 100%; }}
    Button.-style-default:disabled {{ border-top: tall {OFF}; border-bottom: tall {OFF}; }}
    Button.-style-default.-textual-compact:disabled {{ border: none; }}
    /* a button whose action is under way (look, #404): on, its colours its own, its caption
       dimmed beside the busy mark, so "under way" doesn't read as "doesn't apply" */
    Button.busy {{ text-opacity: 55%; }}
    #session-steps-rows {{ height: auto; max-height: 60vh; }}
    #conversation-buttons #mode, #session-buttons Button.wide {{ column-span: 2; }}
    #dialog {{ width: 80; max-width: 100%; height: auto; max-height: 100%; overflow-y: auto; padding: 1 2;
               background: #000000; color: {MATRIX}; border: thick #ff2a6d; }}
    .dialog-title {{ color: #ffd300; text-style: bold; }}
    .dialog-prompt {{ width: 1fr; }}   /* wraps, the dialog growing with it */
    #dialog TextArea {{ height: 8; }}
    .buttons {{ height: 3; }}
    #dialog.wide {{ width: 120; }}
    #adopt-list {{ height: 16; }}
    #adopt-hint {{ color: #ffd300; }}
    #fork-items {{ height: auto; max-height: 12; background: #000000; }}
    #mcp-rows {{ height: auto; max-height: 20; }}
    .mcp-row {{ height: auto; }}
    .mcp-text {{ width: 1fr; }}
    #fork-where {{ background: #000000; }}
    #fork-warning {{ color: #ffd300; }}
    #model-row {{ height: auto; }}
    #model-row Select {{ width: 1fr; }}
    #models {{ height: auto; max-height: 8; background: #000000; }}
    #cwd-row {{ height: auto; }}
    #cwd {{ width: 1fr; }}
    #folders {{ height: 20; background: #000000; }}
    #dialog.invite {{ width: 64; }}
    #invite-hint {{ color: #999999; margin: 1 0; }}
    #tour-notes-scroll {{ height: auto; max-height: 20; }}
    #tour-notes-text, #tour-line, #tour-stop-esc {{ margin: 1 0 0 0; color: #ffd300; }}
    #invite-buttons.stacked {{ layout: vertical; height: auto; }}
    #invite-buttons.stacked Button {{ width: 100%; }}
    /* the helper chat: a drawer down the right-hand side, the screen showing through left of it */
    HelperDrawer {{ align: right top; }}
    #helper {{ width: 64; max-width: 100%; height: 100%; padding: 0 1; background: #000000; color: {MATRIX};
               border-left: thick #ff2a6d; }}
    #helper-chat {{ height: 1fr; }}
    #helper-chat Static {{ margin: 1 0 0 0; }}
    #helper-status {{ height: 1; color: #777777; text-style: italic; }}
    #keys-dialog {{ width: 100; max-width: 100%; height: 90%; background: #000000; color: {MATRIX};
                    border: thick #ff2a6d; padding: 0 1; }}
    /* selected text black on white: the theme's dark teal hid the characters (#52) */
    Screen > .screen--selection, TextArea > .text-area--selection, Input > .input--selection {{
        background: #ffffff; color: #000000; }}
    /* one-cell knurled scrollbars (KnurlRender, #55): teal, brighter on hover, white in the hand */
    Widget {{ scrollbar-size-vertical: 1; scrollbar-size-horizontal: 1; scrollbar-color: #05d9e8;
         scrollbar-color-hover: #5ff0fa; scrollbar-color-active: #ffffff; scrollbar-background: #000000;
         scrollbar-background-hover: #000000; scrollbar-background-active: #000000;
         scrollbar-corner-color: #000000; }}
    /* the rule above outranks Textual's own zero sizes, so put them back (NO_BARS): no bars
       on code; none in an Input, whose one row a bar would cover; none on the footer */
    MarkdownFence {{ scrollbar-size-vertical: 0; scrollbar-size-horizontal: 0; }}
    Input {{ scrollbar-size-horizontal: 0; }}
    Footer {{ scrollbar-size-vertical: 0; scrollbar-size-horizontal: 0; }}
    """

    # keys shown in upper case, the usual convention: Alt+V is alt and the v key, not Shift+V. Every
    # one has a modifier (or is F1), so it acts from a text box too (#189)
    BINDINGS = [
        # the answer-box keys are off the footer: the hint under the box gives them (hint)
        Binding("ctrl+enter", "submit", "Submit", show=False, key_display="Ctrl+Enter"),
        Binding("ctrl+j", "submit", "Submit", show=False),   # Ctrl+Enter, as most terminals send it
        # Alt+S (#124): Ctrl+Shift+Enter can't be told from Ctrl+Enter in Windows Terminal. A terminal
        # sends it as a printable s, but the app's binding takes it before the answer box types it
        Binding("alt+s", "submit(True)", "Send now", show=False, key_display="Alt+S"),
        Binding("ctrl+s", "send_session", "Send", show=False, key_display="Ctrl+S"),
        Binding("ctrl+t", "toggle_mode", "Mode", key_display="Ctrl+T"),
        Binding("ctrl+r", "recall", "Edit queued", show=False, key_display="Ctrl+R"),
        Binding("ctrl+z", "undo", "Undo", show=False, key_display="Ctrl+Z"),   # a text box's own Ctrl+Z first
        # New, Adopt and Relaunch all act on no one session, so they're here, not buttons (#62)
        Binding("alt+n", "new_session", "New", key_display="Alt+N"),
        Binding("alt+a", "adopt", "Adopt", key_display="Alt+A"),
        Binding("alt+shift+l", "relaunch_all", "Relaunch all", key_display="Alt+Shift+L"),
        Binding("alt+shift+m", "mcp_servers", "MCP servers", show=False, key_display="Alt+Shift+M"),
        Binding("escape", "clear_filter", "All sessions", key_display="Esc"),
        # one key, two bindings: the footer shows the one that applies (check_action)
        Binding("alt+v", "show_finished(True)", "Show finished", key_display="Alt+V"),
        Binding("alt+v", "show_finished(False)", "Hide finished", key_display="Alt+V"),
        Binding("f1", "help", "Keys", key_display="F1"),
        Binding("alt+q", "helper", "Ask", key_display="Alt+Q"),   # the helper chat (HelperDrawer)
        # a doc item in Detail (.plan/docs-section.md): split or tabbed, and the tabs
        Binding("ctrl+l", "doc_layout", "Doc layout", show=False, key_display="Ctrl+L"),
        # priority: a scrolling container's own (page left and right) would take them first; they
        # act only while a tabbed doc shows (check_action), else go on as before
        Binding("ctrl+pageup", "doc_tab(-1)", "Doc's tab before", show=False, priority=True),
        Binding("ctrl+pagedown", "doc_tab(1)", "Doc's tab after", show=False, priority=True),
        Binding("alt+shift+b", "open_in_browser", "Browser", key_display="Alt+Shift+B"),   # while a doc shows (#436)
        Binding("alt+t", "tour", "Tour", key_display="Alt+T"),   # shown while the badge is (check_action)
        Binding("ctrl+q", "quit", "Quit", key_display="Ctrl+Q"),
        *BUTTON_KEYS,
    ]

    def get_driver_class(self):
        """Textual's own choice, but its terminal driver swapped for one that keeps Alt keys (#374)."""
        driver = super().get_driver_class()
        return AltKeysDriver if driver is LinuxDriver else driver

    def __init__(self, store: Store | None = None, client=None):
        """client: the daemon's (client.RemoteClient); else a hub of this app's own, in
        process, on store (--local, and the tests)."""
        super().__init__()
        ScrollBar.renderer = KnurlRender   # Textual's hook for every scrollbar: a class variable
        self.client = client or LocalClient(store, spawn=self.spawn, post=self.post)
        # the hub in process and its store, for --local alone: through the daemon, neither is this app's
        self.hub = None if self.client.remote else self.client
        self.store = self.client.store
        self.kept = Unsent()   # text typed but not submitted: this client's, not the hub's
        self.frame = 0
        self.eye_frame = 0   # the frame the busy sessions' eyes last moved on (animate)
        self.animation = None   # animate's timer: none at 0 fps (features.animation_fps)
        # since you were away (#223): the last input, when it was last kept, the card's window,
        # its Needs-you lines as first shown, what QUIET held then, and its lines as drawn
        self.last_input = self.input_kept = self.away_window = self.away_shown = None
        self.away_woken = False   # the key in hand is the Esc that brought the card: it leaves the card up
        self.away_needs, self.away_quiet = [], {}
        self.started = 0.0   # when the animation's time starts (animate)
        self.half_frame = 0   # the frame // 2 the eyes and panes last moved on (animate)
        self.blink = False   # whether the busy dots were last dimmed (animate, dot_dimmed)
        self.steps_chosen = False   # the first-press dialog answered, here or before (first_press)
        self.steps_reading = False   # first_press's read under way: another press waits with it
        self.doc_busy: set[str] = set()   # the docs with a save under way or its prompt open (save_doc)
        self.doc_waiting: dict[str, DocSave] = {}   # the newest save of each asked meanwhile, to go next
        self.efforts: dict[str, list[str]] = {}
        self.drops_across: dict[str, dict] = {}   # the drags across groups under way, by list (drop_row)   # each session's efforts asked and not yet landed, shown meanwhile (set_effort)
        self.steps_waiting: dict[tuple, Callable[[], None]] = {}   # the presses first_press holds, by button and target
        self.animating = True   # whether it runs: paused while unfocused with nothing busy (pace)
        self.input_at = -REST   # when the last key, click or pointer move came: the animation rests after it (frame_due)
        self.pressed_at = -TICK_WAIT   # when the last key or click came: the refresh waits after it (tick)
        # the permission dialog (#423, offer_permission): the refs dismissed while prompts_for has
        # stayed selected, each open permission's (body, offers_rule) as read, and the read under way
        self.prompts_for: str | None = None
        self.prompts_dismissed: set[str] = set()
        self.prompt_reads: dict[tuple[str, str], tuple[str, bool]] = {}
        self.prompt_reading: tuple[str, str] | None = None
        self.refreshed_at = self.wall()   # when the tick last refreshed: typing on holds it off at most TICK_HOLD (tick)
        self.tick_owed = None   # the timer of a refresh the tick skipped for input, due once it goes quiet (tick)
        self.pane_slow_said: dict[tuple[str, str], float] = {}   # when each pane's hook was last logged as slow (each_pane)
        self.frame_period = 0.0   # seconds between animate's timer's fires (frame_due)
        self.fired_at = None   # when animate's timer last fired, and when a frame last drew, by WheelhouseApp.wall (frame_due)
        self.drawn_at = -1.0
        self.slow_until = 0.0   # a late frame's slow pace lasts until then (frame_due)
        self.filter_sid: str | None = None
        self.followed: str | None = None   # the session last followed, which a key picks again (SessionList.reveal)
        self.cycles_seen: set[tuple] | None = None   # the compaction cycles under way at the last refresh (focus_compactions)
        # the dwell (DWELL): what the person is looking at, (selection, screen), its generation,
        # bumped whenever that changes, and its one-shot timer, running only while they rest
        self.dwelling: tuple | None = None
        self.dwell_gen = 0
        self.conversations_tried: dict[str, float] = {}   # ... and when a fetch that brought nothing landed
        self.conversations_asked: set[str] = set()   # conversations being fetched on a thread (conversation)
        self.detail_gen = 0   # Detail's shows, numbered: one overtaken is dropped (show_detail)
        self.older_asked: tuple | None = None   # (session, Detail's text) when a page more was last asked for (reached_top)
        self.detail_waiting = False   # a show from the top under way (show_detail)
        self.detail_timer = None   # a show waiting for the selection to rest (show_detail)
        self.dwell_timer = None
        self.picked: tuple | None = None   # the selection the person last made, not the app (saw)
        # a session launched or forked here, selected once its row shows (paint_sessions), and
        # the selection when it was asked for: one the person changes meanwhile stays theirs (#116)
        self.select_new: str | None = None
        self.select_from: tuple | None = None
        self.fork_from: dict[str, tuple | None] = {}   # each session's Fork pressed here: the selection then
        # where each list's cursor was last left by the app, or settled (settle): a cursor
        # anywhere else is the person's move, not yet acted on
        self.items_cursor: str | None = None
        self.sessions_cursor: str | None = None
        # the selected item's key and its rank as it was shown when selected: it keeps that
        # place while selected, re-sorting once the selection moves on (ranked)
        self.pin: tuple[str, tuple, str] | None = None   # the selected item's key, its rank and group as shown
        self.rank_tokens: dict[str, str] = {}   # each shown item's group (ordering.item_key), as shown
        # the selected session's, as the item's (D113): its sort key as shown when selected,
        # held while it stays selected, so its own activity never moves it under the cursor
        self.session_pin: tuple[str, tuple] | None = None
        self.session_ranks: dict[str, tuple] = {}
        self.session_tokens: dict[str, str] = {}   # each session's group as shown, the pinned one's held
        self.session_repin: set[str] = set()
        # items the person just closed or reopened (close), or whose permission they answered
        # (answer_permission): pinned where they go
        self.repin: set[str] = set()
        # the rows Delete just took, children included: a highlight they took goes above them (above_deleted)
        self.deleted: set[str] = set()
        # the rows a Delete has taken whose hub call hasn't landed yet (delete_off_thread): kept off
        # the inbox by every paint meanwhile, so a refresh racing the call never brings them back
        # counted, as two Deletes under way may both hold a row (a family and a marked child)
        self.going: collections.Counter[str] = collections.Counter()
        self.calls: list[threading.Event] = []   # each Delete's calls, set once made: the app's close waits for them
        # each command sent on the lane (send_off), set once made: those after it wait for it, and so
        # does a Delete asked after it, and the app's close
        self.sending: list[threading.Event] = []
        self.holding: set[threading.Event] = set()   # those of them a key waits for (send_off's shown)
        self.lane_jobs: list[Callable[[], None]] = []   # the commands waiting their turn on the lane (on_lane)
        self.lane_lock = threading.Lock()
        self.lane_running = False   # a worker is running them (drain_lane)
        self.lane_closed = threading.Event()   # set as the app closes: a call still waiting its turn isn't made (wait_turn)
        self.undoing = False   # a Ctrl+Z's calls under way (action_undo): Delete and Ctrl+Delete refused meanwhile
        self.deleting = 0   # those Deletes and Ctrl+Zs, counted: Ctrl+Z, Ctrl+R and a pin wait for them (behind_deletes)
        self.behind: list[tuple[set, int, Callable[[], None]]] = []   # what waits, in the order asked: the calls it waits for, its number
        self.act_numbers = itertools.count()   # each act on the inbox numbered as typed (#312): Ctrl+Z undoes the last typed before it
        self.undos: dict[int, tuple[str, list]] = {}   # what Ctrl+Z undoes, by the act's number: said, and the rows as they stood (undoable)
        self.undo_waits: set[int] = set()   # the numbers of the Ctrl+Zs waiting for a Delete to land (action_undo)
        self.acting: int | None = None   # the number of the act landing or let through now (as_typed)
        self.ranks: dict[str, tuple] = {}   # each item's rank as last shown
        self.cleanse_due: datetime | None = None   # when autocleanse next hides a row shown (listable)
        self.preparing: int | None = None   # the inbox version a worker is sorting (prepare_items)
        self.arranged: tuple | None = None   # arrangement's last answer, and its stamp
        self.true_ranks: tuple[dict, dict] = ({}, {})   # ... and as it sorts, unpinned, with its group (arrow_only)
        self.sort_keys: dict[tuple, tuple] = {}   # each item's sort key as it stands (sort_key)
        self.detail_parts_found: list = []   # detail_boxes, once found
        self.cells_kept: dict[tuple, tuple] = {}   # each inbox row's cells as last made (item_cells)
        self.tour_offered: tuple | None = None   # tour_offer's last answer, and what it was for
        self.items_painted: tuple | None = None   # what the last paint_items read and left (items_state), its rows' values
        self.show_finished = False   # finished items (store.standing), after the rest
        # minutes a completed (settled) item stays in sight before it's hidden as the finished are
        # (completed_hidden, #235), read once: the setting comes from the flag or a .env
        self.autocleanse = features.autocleanse_minutes()
        # when Ctrl+Z or Ctrl+R last brought each row back, by key: its minutes start again from
        # then, kept here, not as updated_at, which places it among the settled (#70)
        self.brought_back: dict[str, datetime] = {}
        self.collapsed: set[str] = set()   # the parent rows whose children are hidden, for this run alone
        self.search_hidden = False   # the search popover's Show hidden, for this run alone (#273)
        self.peeked: str | None = None   # an item search showed in Detail though the inbox hides it: kept hidden (#273)
        # each list's sort (ordering.py), kept per TUI under layout.sort.*: read as the app starts
        self.item_sort, self.session_sort = ordering.ITEMS_DEFAULT, ordering.SESSIONS_DEFAULT
        # each list's rows that change sides (an item settling, a session parked) fall or rise
        # there (T66, T71): a frame repaints the list, but not while a key lands (tick)
        self.session_sink = Sink(lambda: self.landing or not self.screen_stack or self.paint_sessions())
        self.item_sink = Sink(lambda: self.landing or not self.screen_stack or self.paint_items())
        # the highlighted row: (session id, item ref), or (session id, None) for the
        # session's conversation, the first row while a session is selected
        self.selected: tuple[str, str | None] | None = None   # its setter restarts the dwell (look)
        self.detail_follows = False   # the detail pane shows a conversation: it follows its newest turn
        # the modules installed, those switched off (claude-wheelhouse modules disable) marked so
        self.modules = api.switch_off(api.load(), api.disabled(self.client.setting(api.DISABLED)))
        self.shown_doc: tuple[str, str] | None = None   # a module's doc in Detail (show_doc): (path, title)
        # what a click on a doc just did, undone if it is a double-click's first (full_screen_soon)
        self.click_opened: ClickOpened | None = None
        self.swallow_up = False   # that double-click's release, kept from the widgets too
        self.went_full = 0.0   # when a double-click last opened or left full screen: a third click isn't another
        self.detail_note: str | None = None   # why nothing is selected, if a module's pick said (unselect)
        self.doc_edits: dict[str, DocEdit] = {}   # each doc's unsaved edits, by its path (DocEditor.edits)
        # a doc item in Detail and full screen (.plan/docs-section.md): split or tabbed (Ctrl+L,
        # kept as DOC_LAYOUT; each place's tab is its DocPanes'), and each doc's quote, the first
        # line of the block last clicked, that a comment on it carries
        self.doc_layout = SPLIT
        self.doc_quotes: dict[tuple[str, str], str] = {}
        # the state dir: the database's, for a module that keeps files of its own
        state_dir = self.store.path.parent if self.store else db_path().parent
        self.loop_lag = LoopLag(state_dir / "app.log")   # the loop's lag, logged (#405)
        self.ctx = api.Context(state_dir, self.module_sessions, self.stats_sid, usage=self.client.usage,
                               set_effort=self.set_effort, session_info=self.show_session_info)
        self.panes: list[Widget] = []   # the modules' widgets, mounted in their slots
        self.pr_branches: dict[str, str] = {}   # each PR's branches, by URL, as the PRs pane last listed them (#424)
        # the helper chat (Alt+Q): its driver, made at the first question, and the chat, kept for the run
        self.helper: helper.Helper | None = None
        self.helper_log: list[dict] = []
        self.helper_reading = ""   # what it's reading as it answers (a tool event), for the status line
        self.weights: dict[str, float] = {}   # each slot's weight in its column, as kept (columns.py)
        self.module_ids: dict[str, str] = {}   # each pane's widget id: the module that has it
        self.pane_homes: dict[str, str] = {}   # each module pane's default slot, as it declares it (hosted)
        self.box_target: tuple | None = None
        self.landing = False   # a key's land under way, which the refresh tick waits out (tick)
        self.held_bars: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()   # by screen (bar_widgets)
        self.pressed: dict[tuple[str, str], Press] = {}   # (sid, button id): its action under way (busy_buttons)
        # each session's Forks pressed here and not yet heard of (heard), by when, on Press.now: one
        # BUSY_FOR old is let go (follow_presses), as a fork can end unsaid (a daemon stopping mid-fork)
        self.forking: dict[str, list[float]] = {}
        self.said: list[tuple[str, str]] = []   # what to say as it opens, (text, severity): how it found the daemon
        self.client.listen(self.heard)
        self.tour: Tour | None = None   # the tour under way (tour.py), painted by show_tour
        self.tour_showing: tuple | None = None   # what show_tour last painted: (dialog id, text)
        self.tour_unanswered: tuple | None = None   # the demo's questions unanswered, as next_question last saw
        self.inbox_scroll: float | None = None   # the inbox's scroll before a tour step first moved it (callout.bring)
        self.spares: dict[type, Dialog] = {}   # a dialog of each kind in SPARES, built and not yet shown (spare)
        self.input_seen = time.monotonic()   # the last key, click or scroll: spares wait for a pause (stock_when_idle)
        self.stocking = False   # stock_when_idle waiting

    def get_default_screen(self) -> Screen:
        return MainScreen(id="_default")

    def spare(self, kind: type["Dialog"]) -> "Dialog":
        """A dialog of kind to open now: the one built while the app was idle (stock), its
        widgets composed, styled and mounted, so opening it is a layout and a frame; or a new
        one, if none is ready or the one ready was made of values that have changed since
        (Dialog.made_of: SDK mode, say, as the daemon's first inbox or a restart tells it).
        Building a dialog is most of what opening one cost (~100 ms of the ~200 New session
        took), so it is done before the key (#385)."""
        ready = self.spares.pop(kind, None)
        if ready is not None and ready.is_running and ready.made is not None and ready.made == ready.made_of():
            return ready
        if ready is not None:
            ready.remove()   # stale: its next built once the app is idle again (Dialog.on_unmount)
        return kind()

    def stock(self, kind: type["Dialog"]) -> None:
        """A dialog of kind built and mounted, not shown, for the next open (spare). Through
        Textual's internals (_get_screen starts a screen without pushing it): see the pin in
        pyproject.toml."""
        if kind not in self.spares and self.is_running:
            self._get_screen(dialog := kind())
            self.spares[kind] = dialog

    def stock_when_idle(self) -> None:
        """Each spare missing built (stock) once no key, click or scroll has come for
        STOCK_AFTER seconds, waiting again after each that comes: building one takes the
        event loop ~100 ms, which a key arriving then would wait behind. One wait at a time."""
        if self.stocking or not self.is_running or all(kind in self.spares for kind in self.SPARES):
            return
        if (wait := self.input_seen + self.STOCK_AFTER - time.monotonic()) > 0:
            self.stocking = True
            self.set_timer(wait, lambda: self.stocked_wait())
            return
        for kind in self.SPARES:
            self.stock(kind)

    def stocked_wait(self) -> None:
        self.stocking = False
        self.stock_when_idle()

    def compose(self) -> ComposeResult:
        with Horizontal(id="title-row"):
            yield TitleBar(id="title")
            yield TourBadge(id="tour-badge")
        with Columns(id="main"):
            with Vertical(id="col-left", classes="column"):
                with slot("left.top"):   # the sessions
                    with Vertical(id="sessions-pane", classes="panel") as pane:
                        pane.border_title = "Sessions"
                        yield SessionList(id="session-list", cursor_type="row", show_cursor=False)   # none selected (D20)
                        yield RowCells("dot", id="session-dots")   # the busy rows' dots and eyes, drawn over the list (#385)
                        yield RowCells("eye", id="session-eyes")
                yield SlotSplitter("left-middle", "col-left")
                yield slot("left.middle")   # the stats module's
                yield SlotSplitter("left-bottom", "col-left")
                with slot("left.bottom"):   # the highlighted session's description, and what can be done to it
                    with Vertical(id="session-info-pane", classes="panel") as pane:
                        pane.border_title = "Session info"
                        with Vertical(id="session-info"):
                            with VerticalScroll(id="session-info-scroll"):
                                yield Static(id="session-info-text")
                            yield Static(id="session-activity")
                        with Grid(id="session-buttons"):
                            for label, id_ in LIFECYCLE:   # compact: one row each
                                yield BarButton(label, id=id_, compact=True, tooltip=BUTTONS[id_])
                        with Grid(id="conversation-buttons"):
                            for label, id_, _ in CONVERSATION:
                                yield BarButton(label, id=id_, compact=True, tooltip=BUTTONS[id_])
            yield Splitter("sessions-pane", "#col-left", "#col-right", "x", default=self.column_width)
            with Vertical(id="col-middle", classes="column"):
                with slot("middle.top"):
                    with InboxPane(id="items-pane", classes="panel") as pane:
                        pane.border_title = "Inbox"
                        yield SearchGlass("🔍", id="search-glass")
                        with hidden(Vertical(id="away-card")):   # after a gap (away.py, #223)
                            with Horizontal(id="away-head"):
                                yield Static(id="away-title")
                                yield AwayClose("✕", id="away-close")
                            yield AwayCard(id="away")
                        yield ItemList(id="items", cursor_type="row")
                # each splitter between the two slots it moves rows between (columns.pairs)
                yield SlotSplitter("middle-middle", "col-middle")
                yield slot("middle.middle")   # the PRs module's (#111): a slot of its own, nothing moved
                yield SlotSplitter("middle-bottom", "col-middle")
                yield slot("middle.bottom")
            yield Splitter("items-pane", "#col-middle", "#col-right", "x", default=self.column_width)
            with Vertical(id="col-right", classes="column"), slot("right"):
                with Vertical(id="detail-pane", classes="panel") as pane:
                    pane.border_title = "Detail"
                    yield hidden(DocTabs(id="detail-tabs"))   # a doc's, tabbed (DocPanes)
                    with ConversationScroll(id="detail-scroll"):
                        yield Transcript(NOTHING_SELECTED, id="detail")
                        yield Vertical(id="detail-more")   # a module's part, scrolling with the thread (detail_parts)
                    yield Vertical(id="detail-bar")   # a module's part, under it: its buttons (detail_parts)
                    yield hidden(Splitter("editor", "#detail-editor", "#detail-scroll", "y", label="editing"))
                    yield DocEditor("#detail", "#detail-pane", self.detail_doc_sends_now, self.paint_detail,
                                    id="detail-editor")
                    yield hidden(Splitter(DOC_THREAD, "#detail-thread-scroll", "#detail-scroll", "y", label="thread"))
                    with hidden(ConversationScroll(id="detail-thread-scroll")):   # a doc's thread (DocPanes)
                        yield Transcript(id="detail-thread")
                    yield Splitter("answer", "#answer", "#detail-scroll", "y")
                    yield PermissionButtons()
                    yield DenyReason()
                    yield CompactButtons()
                    yield RunButtons()
                    yield Compose(id="answer")
                    yield Hint(classes="answer-hint")
                    yield CompactorOverlay(id="compactor-overlay")   # a compaction's art, over the conversation (#324)
        yield SendBar()
        yield SteadyFooter()

    async def on_mount(self) -> None:
        await self.mount_panes()
        # held, not queried: timers fire while a dialog is on top and during shutdown
        self.title_bar = self.query_one("#title", TitleBar)
        self.badge = self.query_one("#tour-badge", TourBadge)
        self.items_table = self.query_one("#items", ItemList)
        self.detail = self.query_one("#detail", Transcript)
        self.detail_scroll = self.query_one("#detail-scroll", VerticalScroll)
        self.compactor_overlay = self.query_one("#compactor-overlay", CompactorOverlay)
        self.compactor_overlay.under, self.detail_scroll.overlay = self.detail_scroll, self.compactor_overlay
        # held: a query walks every doc block
        self.answer_splitter = next(s for s in self.query("#detail-pane > Splitter") if s.key == "answer")
        self.detail_editor = self.query_one("#detail-editor", DocEditor)
        self.detail_panes = DocPanes(self.query_one("#detail-pane"), "detail")
        self.doc_layout = TABBED if self.client.setting(DOC_LAYOUT) == TABBED else SPLIT
        self.answer = self.query_one("#answer", Compose)
        self.session_list = self.query_one("#session-list", SessionList)
        self.session_list.watch(*self.query(RowCells))
        self.session_list.sink, self.items_table.sink = self.session_sink, self.item_sink
        self.session_info = self.query_one("#session-info-text", Static)
        self.session_activity = self.query_one("#session-activity", Static)
        self.conversation_buttons = self.query_one("#conversation-buttons", Grid)
        self.session_buttons = self.query_one("#session-buttons", Grid)
        self.session_controls = list(self.query("#session-info-pane Grid, #session-info-pane Grid Button"))   # theirs and they
        # no Tab stops (tab_stops), nor taken by a click, which leaves the answer box where it was
        self.query_one("#session-info-scroll").can_focus = False
        for key in (*RETIRED_LAYOUT, *columns.OLD_KEYS):   # once: after that they're gone
            if self.client.setting(LAYOUT + key) is not None:
                self.client.set_setting(LAYOUT + key, None)
        for splitter in self.query(Splitter):   # the sizes the person dragged to, last time
            # one beside a collapsed slot keeps its stylesheet's size: a share there would
            # size a slot that has the column to itself; a column's weights size a SlotSplitter
            if not isinstance(splitter, SlotSplitter) and splitter.display and (stored := share(self.client.setting(LAYOUT + splitter.key))) is not None:
                splitter.apply(stored)
        self.weights = columns.kept(self.client.setting(LAYOUT + columns.WEIGHTS_KEY))
        self.eye_col = self.session_list.add_columns(*SESSION_LABELS, "")[-1]
        self.item_sort = self.kept_sort("items")
        self.session_sort = self.kept_sort("sessions")
        self.paint_session_header()
        self.client.start(self.post)   # the daemon's stream, now there's an app to tell
        self.stock_when_idle()
        self.started = self.now()
        if fps := features.animation_fps():   # 0: no animation, the title and eyes drawn still
            self.frame_period = 1 / min(fps, EYES_FPS)
            self.animation = self.set_interval(self.frame_period, self.frame_due)
        self.paint_title()
        self.set_interval(1.0, self.tick)
        # a screen over the inbox, or a thread opened, is a break in looking: the dwell restarts
        self.screen_change_signal.subscribe(self, lambda _: self.look(), immediate=True)
        self.refresh_data()
        # what's loaded by the first paint lives as long as the app: kept out of the full
        # collections, which otherwise walk it all, a pause typing can feel, every few seconds
        self.call_after_refresh(lambda: (gc.collect(), gc.freeze()))
        for text, severity in self.said:
            self.notify(text, severity=severity)
        kind, found = self.tour_offer()
        if kind == TOUR:
            self.push_screen(TourInvite(), self.offer_answered)
        elif kind == TOPUP:   # Q120 C: only when a tour dialog has new tips; else the badge alone
            self.push_screen(TourInvite(upgrade_text(found)), self.topup_answered)
        # a start is a return too, from the last input kept (away.LAST_INPUT); none kept, no card
        self.touched(away.parse(self.client.away().get("last_input")))

    def on_unmount(self) -> None:
        """The daemon's stream let go as the app closes: nothing posts to it after. The
        helper's claude, if one runs, stopped. The last input kept, for the next start's card."""
        self.loop_lag.write()   # what the last LAG_EVERY ticks left unlogged
        if self.last_input is not None and self.last_input != self.input_kept:
            self.client.note_input(away.stamp(self.last_input))
        deadline = time.monotonic() + CALLS_WAIT   # in all, however many are queued on a daemon that hangs
        for made in [*self.calls, *self.sending]:   # a Delete's calls and the commands under way finish first
            made.wait(max(0.0, deadline - time.monotonic()))
        self.lane_closed.set()
        self.client.disconnect()
        if self.helper is not None:
            self.helper.stop()
        if getattr(self, "doc_server", None) is not None:
            self.doc_server.close()

    def column_width(self, splitter: Splitter) -> int | None:
        """A column's width with none dragged: the stylesheet's 45 (Q113) where there's room.
        On a narrow terminal the columns at their default give way in proportion, each down
        to its minimum, so Detail keeps DETAIL_ROOM. A dragged column keeps its width."""
        main = splitter.parent
        if not (room := main.size.width):
            return None   # not laid out yet: the stylesheet's
        columns = [s for s in main.children if isinstance(s, Splitter) and s.display]
        spare = room - len(columns) - DETAIL_ROOM - sum(s.fraction * room for s in columns if s.fraction is not None)
        giving = {s.panes()[0]: s for s in columns if s.fraction is None and s.panes()}
        widths = {}
        while giving:   # those held at their minimum leave the rest to share what's left
            total = sum(pane.styles.base.width.value for pane in giving)
            widths = {pane: min(pane.styles.base.width.value, pane.styles.base.width.value * spare / total)
                      for pane in giving}
            held = {pane for pane, width in widths.items() if width < giving[pane].minimum(pane)}
            if not held:
                break
            for pane in held:
                spare -= giving.pop(pane).minimum(pane)
                widths[pane] = None
        pane = splitter.panes()[0]
        return splitter.minimum(pane) if widths.get(pane) is None else int(widths[pane])

    def fit_layout(self) -> None:
        """The panes' sizes kept within the terminal: one kept from a wider one shrinks."""
        if self.screen_stack:
            fit(self.screen_stack[0].query(Splitter))
            self.lay_columns()

    def refit(self) -> None:
        """Fit again once laid out: a pane's content changed height, not the terminal."""
        self.call_after_refresh(self.fit_layout)

    def on_click(self, event: events.Click) -> None:
        if event.chain == 2 and not (event.button == 1 and self.full_screen_click(event)):
            select_word(self.screen, event.screen_x, event.screen_y)

    def full_screen_click(self, event: events.Click) -> bool:
        """A double-click on what Detail shows, an item or a module's doc, opens it full
        screen, as Enter on its inbox row does; one on a full-screen item's thread or doc goes
        back, as Esc does (#253). Not on a button or a scrollbar there, nor a link, whose click
        is its own (stopped before it gets here), nor on a conversation, which has no full
        screen. The editor the double-click's first click opened on a doc, still unedited,
        closes again: that click was half of this one. False where it does nothing."""
        widget, screen = event.widget, self.screen
        if widget is None or not any(w.id in FULL_SCREEN_AREAS for w in widget.ancestors_with_self) \
                or any(isinstance(w, (Button, ScrollBar)) for w in widget.ancestors_with_self):
            return False
        return self.go_full()

    def full_screen_soon(self, event: events.MouseDown) -> bool:
        """A press where a click on a doc just opened its editor, soon enough to make a
        double-click of it: the editor has taken the room under the pointer (split, the lower
        rows; tabbed, the whole pane), so the press is taken here, before the editor or its
        splitter can take it for a double-click of their own (#253)."""
        opened = self.click_opened
        if opened is None or event.button != 1 or event.is_forwarded or event.screen_offset != opened.at \
                or time.monotonic() - opened.when > self.CLICK_CHAIN_TIME_THRESHOLD:
            return False
        self.swallow_up = True
        self.go_full()
        return True

    def go_full(self) -> bool:
        """What the screen in front shows full screen, or back from it: the double-click's
        work (full_screen_click, full_screen_soon). False where there's nothing to go to."""
        screen, now = self.screen, time.monotonic()
        main = screen is self.screen_stack[0]
        if main and not self.shown_doc and not (self.selected and self.selected[1]) \
                or not main and not isinstance(screen, (ThreadView, DocView)) \
                or now - self.went_full <= self.CLICK_CHAIN_TIME_THRESHOLD:
            return False
        self.went_full = now
        self.undo_click()
        screen.clear_selection()   # Textual's double-click selected the whole transcript
        if not main:
            screen.action_leave()
        elif self.shown_doc:
            self.open_doc(*self.shown_doc)
        else:
            self.saw(*self.selected)
            self.open_full(*self.selected)
        return True

    def undo_click(self) -> None:
        """What a double-click's first click did on a doc undone (click_opened): its editor
        closed, still unedited, the quote it took and the tab it showed as before."""
        opened, self.click_opened = self.click_opened, None
        if opened is None or opened.editor.key is None or opened.editor.edited \
                or time.monotonic() - opened.when > 2 * self.CLICK_CHAIN_TIME_THRESHOLD:
            return
        opened.editor.close()
        if opened.target is not None:
            if opened.quote is None:
                self.doc_quotes.pop(opened.target, None)
            else:
                self.doc_quotes[opened.target] = opened.quote
            self.paint_quote()
        if opened.panes is not None:
            opened.panes.tab = opened.tab
        self.repaint_doc()

    # right-click, as in a terminal

    async def on_event(self, event: events.Event) -> None:
        """Right-click on a session in the session list opens its menu (session_menu);
        elsewhere it copies the selection, or with none pastes. The press never reaches
        the widgets: an answer box would move its cursor and drop its selection, and the
        screen would take it for a click and clear its own."""
        woke = False
        if isinstance(event, (events.Key, events.MouseEvent)) and not event.is_forwarded:
            self.input_at = self.wall()   # the animation rests a moment (frame_due)
            if isinstance(event, (events.Key, events.MouseDown)):
                self.pressed_at = self.input_at   # and the refresh waits (tick)
        if isinstance(event, (events.Key, events.MouseDown, events.MouseScrollDown, events.MouseScrollUp)) \
                and not event.is_forwarded:
            shown = self.away_window
            self.input_seen = time.monotonic()
            self.touched()
            woke = isinstance(event, events.Key) and event.key == "escape" and self.away_window not in (None, shown)
        if isinstance(event, events.MouseDown) and not event.is_forwarded:
            self.swallow_up = False   # a swallowed press released outside the terminal: not this one's
            if self.full_screen_soon(event):
                return
        if isinstance(event, events.MouseUp) and self.swallow_up and not event.is_forwarded:
            self.swallow_up = False
            return
        if isinstance(event, (events.MouseDown, events.MouseUp)) and event.button == 3 and not event.is_forwarded:
            if isinstance(event, events.MouseDown) and not (self.session_menu(event) or self.pane_menu(event)):
                self.right_click(event)
            return
        if isinstance(event, events.Key) and not event.is_forwarded:
            self.away_woken = woke
            try:
                await self.take_key(event)   # an Esc that woke the screen acts where it was aimed, but not on the card
            finally:
                self.away_woken = False
            return
        await super().on_event(event)

    async def take_key(self, event: events.Key) -> None:
        """Every key, one rule: it acts once what the keys before it set in motion has landed
        (land), on what has focus then, so a burst (type-ahead) ends as the same keys typed
        slowly do. Its binding acts at once, from the focus up as Textual resolves them (a key
        a text box types is no one else's); a key no binding takes goes to the focus.
        Textual's own way sent each key to a widget as it arrived but acted on its binding
        only once it came back up, so a later key could move the focus or a cursor first."""
        self.app_focus = True
        # a character typed into a text box reads nothing a command changes: it never waits for one
        await self.land(commands=not (event.is_printable and isinstance(self.focused, (TextArea, Input))))
        if self._exit or not self.screen_stack:   # quitting (Ctrl+Q), or quit as it landed: nothing to act on
            return
        if self.focused is not None:
            self.screen._clear_tooltip()
        if event.key == "escape" and (lists := [t for t in (getattr(self, "items_table", None), getattr(self, "session_list", None))
                                            if t is not None and t.dragging]):
            lists[0].end_drag(drop=False)   # a drag let go: nothing moves, and Esc does nothing else
            return
        if event.key == "escape" and self.screen_stack and (titles := [s for s in self.screen_stack[0].query(Slot) if s.dragging]):
            titles[0].end_drag(drop=False)   # a pane's drag by its title, likewise
            return
        if event.key == "escape" and self.screen is self.main_screen \
                and (overlay := getattr(self, "compactor_overlay", None)) is not None and overlay.dismiss():
            return   # the compaction's overlay hidden for the rest of its cycle, and Esc does nothing else (#324)
        if event.key == "escape" and self.esc_ends_tour():
            return
        if self.type_to_thread(event):
            return
        if self.prompt_aside(event):   # the permission dialog steps aside for the key (#423)
            await self.screen.dismiss(None)
        if not (await self._check_bindings(event.key, priority=True) or await self._check_bindings(event.key)):
            if event.key.startswith("alt+") and isinstance(self.focused, (TextArea, Input)):
                return   # an Alt key bound elsewhere (a list's): never typed as its letter (#189)
            (self.focused or self.screen)._forward_event(event)
        if isinstance(self.focused, (TextArea, Input)):   # queued behind the key, which restarts the blink if sent there
            self.focused.call_later(self.hold_cursor, self.focused)

    def esc_ends_tour(self) -> bool:
        """Esc ends the tour at any time (Doug, #101 4), once LeaveTour says so (#174): on the
        main screen while a tour box shows, wherever focus is, and in New session opened for
        the demo, which closes with it. Not under any other dialog or screen, whose Esc is its
        own, nor while Deny's reason is open. The principles' own Esc does the same (TourStop:
        tour_answered). Whether it was the tour's."""
        if self.tour is None:
            return False
        form = self.screen if isinstance(self.screen, NewSession) and self.screen.tour else None
        if form is None and (self.screen is not self.screen_stack[0] or not self.screen.query(TourCallout)
                             or any(r.target is not None for r in self.screen.query(DenyReason))
                             or self.esc_is_focus_own()):
            return False
        self.ask_leave_tour(form)
        return True

    def esc_is_focus_own(self) -> bool:
        """Whether the widget with focus, or one holding it within the screen, binds Esc itself
        (a doc's editor closing, say): its Esc, never the tour's (Doug, #174)."""
        for w in self.focused.ancestors_with_self if self.focused is not None else ():
            if isinstance(w, Screen):
                return False
            if "escape" in w._bindings.key_to_bindings:
                return True
        return False

    def ask_leave_tour(self, form: "NewSession | None" = None, stay: Callable[[], None] | None = None) -> None:
        """LeaveTour asked: leaving ends the tour (end_tour), closing the demo's New session
        (`form`) with it; staying calls `stay`, if given."""
        def answered(leave: bool) -> None:
            if leave:
                if form is not None and form.is_active:
                    form.action_cancel()
                self.end_tour()
            elif stay is not None:
                stay()
        self.push_screen(LeaveTour(), answered)

    def hold_cursor(self, box: TextArea | Input) -> None:
        """A key pressed in a text box: its cursor shows solid until QUIET passes with no key,
        so it can be seen while a key is held. Textual restarts the blink only for a key the
        box itself gets, and a key that moves the cursor is a binding (take_key)."""
        box._pause_blink(visible=True)
        # each box its own spell: a key in another (a dialog's, over this one) leaves it running,
        # as closing the dialog gives this box no Focus to restart its blink
        if (timer := getattr(box, "quiet_timer", None)) is not None:
            timer.stop()
        # a box that has lost focus meanwhile keeps the hidden, paused cursor Textual gave it
        box.quiet_timer = self.after(QUIET, lambda: box.has_focus and box._restart_blink())

    async def _on_key(self, event: events.Key) -> None:
        # a key the widgets let through: its bindings were tried as it arrived (take_key)
        event.prevent_default()

    def session_menu(self, event: events.MouseDown) -> bool:
        """A right-click on a session's row in the session list (#125): the session selected,
        as a click selects it, and a menu of its buttons at its row (SessionMenu), the
        one chosen pressed as a click on it would be. Only on the row itself, the topmost
        widget there (not a tour callout over it, nor the list's scrollbar). Whether the
        click was one."""
        table = self.session_list
        if self.screen is not self.screen_stack[0] or not table.display:
            return False
        try:
            under, _ = self.screen.get_widget_at(event.screen_x, event.screen_y)
        except Exception:
            return False
        if under is not table:   # a callout over it, or its scrollbar (a widget of its own)
            return False
        self.settle()   # the cursor where the keys before it left it, as a click finds it (SessionList._on_click)
        top = table.content_region.y + (table.header_height if table.show_header else 0)   # the first row's line
        row = event.screen_y - top + int(table.scroll_y)
        if event.screen_y < top or not 0 <= row < table.row_count or table.blank(row):
            return False
        sid = table.keys()[row]
        if (s := next((x for x in self.sessions if x["id"] == sid), None)) is None:   # gone as the list rebuilds
            return False
        if self.current_session() != sid or self.filter_sid != sid:
            with table.prevent(DataTable.RowHighlighted):
                table.move_cursor(row=row, animate=False)
                table.show_cursor = True
            self.follow(sid)
        self.paint_session_info()

        def chosen(button_id: str | None) -> None:
            if button_id is None:
                return
            if button_id == "handover":   # no button of its own (#257)
                self.handover(sid)
                return
            button = self.screen_stack[0].query_one(f"#{button_id}", Button)
            # the menu's caption: the one under the list is the session selected now's (#128)
            label = next(caption for id_, caption, *_ in menu.buttons if id_ == button_id)
            if self.current_session() != sid or not showing(button):   # since the menu opened
                self.notify(f"{label} no longer applies to this session", severity="warning")
            elif button.disabled:
                self.notify(f"{label}: nothing to do", severity="warning")
            elif button.has_class("busy"):   # since the menu opened
                button.say_busy()
            else:
                button.press()
        menu = SessionMenu(sid, self.display_name(s), self.session_menu_buttons(s),
                           Offset(event.screen_x, event.screen_y))   # the row's line: the row clicked
        self.push_screen(menu, chosen)
        return True

    def pane_menu(self, event: events.MouseDown) -> bool:
        """A right-click in a module's pane whose widget there, or an ancestor of it, gives a
        menu for the point (api.Menu, #138): the menu at the row, the entry chosen handed
        back. Only on the main screen, the topmost widget there. Whether it opened one."""
        if self.screen is not self.screen_stack[0]:
            return False
        try:
            under, _ = self.screen.get_widget_at(event.screen_x, event.screen_y)
        except Exception:
            return False
        for node in under.ancestors_with_self:
            if callable(menu_at := getattr(node, "menu_at", None)):
                menu = menu_at(event.screen_x, event.screen_y)
                if menu is None:
                    return False
                self.push_screen(PaneMenu(menu, Offset(event.screen_x, menu.line)),
                                 lambda chosen: chosen is not None and menu.chosen(chosen))
                return True
        return False

    def session_menu_buttons(self, s) -> list[tuple[str, str, bool, bool]]:
        """A session's buttons for its menu: (id, caption, disabled, shown), as under the list."""
        hosted = runner(s) == "sdk" and self.running(s["id"]) and not s["shell"]
        return [(id_, str(caption), disabled, shown) for id_, caption, disabled, shown
                in self.lifecycle_buttons(s) + self.controls(s)] + \
            [("handover", HANDOVER, busied("handover" in self.busy_buttons(s)), hosted)]   # the menu's alone (#257)

    def right_click(self, event: events.MouseDown) -> None:
        """Copies the selection in a pane, else in the box clicked (or focused); with none,
        pastes into that box."""
        try:
            under, _ = self.screen.get_widget_at(event.screen_x, event.screen_y)
        except Exception:
            under = None
        box = under if isinstance(under, (TextArea, Input)) else self.focused
        box = box if isinstance(box, (TextArea, Input)) else None
        text = self.screen.get_selected_text() or (box and box.selected_text)
        if text:
            self.copy_to_clipboard(text)
            self.screen.clear_selection()
            self.notify("copied")
        elif box is not None and not getattr(box, "read_only", False):
            self.screen.set_focus(box)
            # exclusive: a second right-click before the clipboard answers supersedes the first
            self.run_worker(functools.partial(self.paste_into, box), thread=True, group="paste", exclusive=True,
                            exit_on_error=False)

    def paste_into(self, box) -> None:
        """On a worker thread: the system clipboard, else the wheelhouse's own last copy,
        pasted as the terminal's own paste arrives, into the box (focused by now). Checked
        again on the UI thread: a later right-click can cancel this one, or focus move, while
        the paste waits there."""
        worker = get_current_worker()
        text = system_clipboard()
        text = self.clipboard if text is None else text

        def land() -> None:
            if self.focused is box and not worker.is_cancelled:
                self.post_message(events.Paste(text))
        if text and not worker.is_cancelled:
            self.call_from_thread(land)

    # periodic work

    @staticmethod
    def now() -> float:
        """The animation's clock (animate): a test runs it on one of its own."""
        return time.monotonic()

    @staticmethod
    def wall() -> float:
        """The clock the animation yields by (frame_due): real time, as input and late timers
        come, apart from the frames' own (now), which a test runs on its own."""
        return time.monotonic()

    def animate(self) -> None:
        """A frame: everything where the time elapsed puts it, counted in FRAMES a second, so
        at any rate (features.animation_fps) the shimmer, the eyes and the bars move at the
        same speed; a lower rate draws fewer of the frames."""
        self.frame = round((self.now() - self.started) * FRAMES)
        self.paint_title()
        # the eyes and panes rest while you type, nothing drawn but what the keys change
        # (D41). No screen at all while the app shuts down, when asking what has focus would raise
        half = self.frame // 2   # FRAMES / 2 a second, as in the dashboard
        blink = dot_dimmed(self.frame)   # the busy dots' flash, which can fall between half frames
        if (half, blink) != (self.half_frame, self.blink) and self.screen_stack and not isinstance(self.focused, Compose):
            moved, self.half_frame, self.blink = half != self.half_frame, half, blink
            self.sweep_eyes()
            if moved:
                self.each_pane("animate", half)

    def frame_due(self) -> None:
        """The animation's timer: a frame (animate), unless it yields (#385). Not within REST
        seconds of a key, click or pointer move, and at SLOW_FPS while the timer fires more than
        LATE seconds late, as it does on a busy core or behind a slow refresh: the input a frame
        would hold up counts for more."""
        # Late is a gap between fires longer than the period: a callback timer isn't told when
        # its fire was due. A timer late by the same amount each time keeps the period's gap, so
        # it shows only when it varies, as a busy core's lateness does, or reaches a period, when
        # Textual's timer drops the beats it missed and the gap doubles
        at, before = self.wall(), self.fired_at
        self.fired_at = at
        if before is not None and at - before - self.frame_period > LATE:
            self.slow_until = at + SLOW_HOLD
        if not self.resting(at, self.drawn_at):
            self.drawn_at = at
            self.animate()

    def resting(self, at: float, drawn_at: float) -> bool:
        """Whether an animation that last drew at `drawn_at` skips the frame due `at`
        (frame_due): within REST of input, or under SLOW_FPS while frames come late."""
        return at - self.input_at < REST or (at < self.slow_until and at - drawn_at < 1 / SLOW_FPS)

    def tick(self, owed: bool = False) -> None:
        """The refresh, each second, skipped while a key lands (land): a refresh settles, and a
        burst's arrows are settled by the keys behind them that act on the cursor, or once the
        burst is done (settle), not wherever a tick falls. Nor once the screens are gone: the
        timer can still fire while the app shuts down, and there is nothing left to paint. Only
        the timer's own fires count to the loop's lag, not an owed refresh's (owed_tick)."""
        if not owed:
            self.loop_lag.fired(self.wall())
        if not self.landing and self.screen_stack:
            self.paint_title()   # the daemon out of reach, said even while the animation rests
            now = self.wall()
            quiet = now - self.pressed_at
            if quiet < TICK_WAIT and now - self.refreshed_at < TICK_HOLD:   # a key or click just came: refreshed once input is quiet (#401)
                if self.tick_owed is None:
                    self.tick_owed = self.after(TICK_WAIT - quiet, self.owed_tick)
            else:
                if self.tick_owed is not None:
                    self.tick_owed.stop()
                    self.tick_owed = None
                self.refreshed_at = now
                self.refresh_data()
        if self.helper is not None:
            self.helper.idle()   # its claude stopped after helper.IDLE quiet seconds

    def owed_tick(self) -> None:
        """The refresh a tick skipped for input (tick), TICK_WAIT after the key or click: run
        now if input has stayed quiet, else put off again, so the data is never more than about
        a second stale once typing stops."""
        self.tick_owed = None
        self.tick(owed=True)

    def paint_title(self) -> None:
        """The title at this frame: one line, never a new size. The daemon out of reach says so
        there, until it's back. Drawn only when its look changes (TitleBar.show)."""
        if self.client.replaced:   # reconnecting won't cure it (#335)
            self.title_bar.show("replaced", Text(f" {self.client.replaced} ", style=UNREACHABLE.style))
        elif self.client.connected:
            self.title_bar.show(shimmer_phase(self.frame), shimmer(self.frame))
        else:
            self.title_bar.show("unreachable", UNREACHABLE)

    def pace(self) -> None:
        """The animation paused while the terminal is unfocused and no session is busy (Doug's
        Q82, option A), resumed when either changes: a still window costs next to nothing. A
        terminal that never reports focus counts as focused (Textual's app_focus starts True)."""
        run = self.app_focus or bool(self.session_list.eyes)
        if self.animation is not None and run and not self.animating:
            self.fired_at = None   # the pause is no late frame (frame_due)
            self.animation.resume()
        elif self.animation is not None and not run and self.animating:
            self.animation.pause()
        self.animating = run

    def refresh_data(self) -> None:
        self.client.refresh()
        self.follow_presses()
        if self.filter_sid and not any(s["id"] == self.filter_sid for s in self.sessions):
            self.clear_filter()   # the followed session went (ended elsewhere): as Esc, no ghost row
        self.client.background()   # in process, the hub's reading: the daemon's hub does its own
        self.paint_sessions()
        if not self.prepare_items():   # the inbox moved: sorted on a worker, painted (Detail with it) as it lands
            self.paint_items()
        self.focus_compactions()
        self.paint_away()
        self.each_pane("tick")
        self.client.finish_relaunches()
        self.paint_session_info()
        self.paint_sendbar()
        self.show_tour()
        self.paint_badge()
        if isinstance(self.screen, (ThreadView, DocView, McpServers)) and self.screen.is_mounted:   # not before its widgets exist
            self.screen.paint()   # an action here (queue, take back) shows at once
        self.offer_permission()

    # the permission dialog (#423)

    def prompts_selected(self, sid: str | None) -> None:
        """A session selected (or none): another than the last, and what was dismissed shows
        again, so switching back to a session blocked on a permission brings its dialog back."""
        if sid != self.prompts_for:
            self.prompts_for = sid
            self.prompts_dismissed.clear()

    def open_permissions(self, sid: str) -> list:
        """A session's open permission items, oldest first."""
        return sorted((it for it in self.client.inbox(sid).items if it["session_id"] == sid
                       and it["kind"] == "permission" and it["status"] == "open"), key=lambda it: it["id"])

    def prompting(self, sid: str | None):
        """The session's row, if its permissions may show as the dialog: run in the wheelhouse
        (not a tab, nor handed to a shell tab), with its host running."""
        s = next((x for x in self.sessions if x["id"] == sid), None) if sid else None
        return s if s is not None and runner(s) == "sdk" and not s["shell"] and self.running(sid) else None

    def offer_permission(self) -> None:
        """At each refresh: the dialog shown takes its place among the session's open
        permissions, or goes once its session isn't selected or its item has closed (answered
        elsewhere, withdrawn). With none shown, the selected session's oldest open permission
        not dismissed opens one, once nothing has been pressed for PROMPT_QUIET, no focused box
        holds unsent text (unsent_in_focus) and nothing else is in front. Its body is read off the UI thread (read_off) first, once."""
        shown = next((s for s in self.screen_stack if isinstance(s, PermissionPrompt)), None)
        sid = self.current_session()
        if shown is not None:
            refs = [it["ref"] for it in self.open_permissions(shown.sid)] if sid == shown.sid else []
            if shown.ref in refs and self.prompting(sid):
                shown.recount(refs.index(shown.ref) + 1, len(refs))
            elif shown.is_active:
                shown.dismiss(PermissionPrompt.GONE)
            return
        if not self.prompting(sid) or self.screen is not self.screen_stack[0] \
                or self.wall() - self.pressed_at < PROMPT_QUIET or self.unsent_in_focus() \
                or any(r.target is not None for r in self.screen.query(DenyReason)):   # denying it in the inbox
            return
        items = self.open_permissions(sid)
        item = next((it for it in items if it["ref"] not in self.prompts_dismissed), None)
        if item is None:
            return
        key = (sid, item["ref"])
        read = self.prompt_reads.get(key)
        if read is None:
            if self.prompt_reading is None:
                self.prompt_reading = key
                self.read_off(lambda: self.client.thread(*key), lambda thread: self.prompt_read(key, thread),
                              lambda e: setattr(self, "prompt_reading", None))
            return
        self.prompt_reads = {k: v for k, v in self.prompt_reads.items() if k[0] == sid}   # none kept for the others
        s = self.prompting(sid)
        self.push_screen(PermissionPrompt(sid, item["ref"], display_name(s), item["title"], read[0], read[1],
                                          items.index(item) + 1, len(items)),
                         lambda answer: self.prompt_answered(key, answer))

    def unsent_in_focus(self) -> bool:
        """Whether the focused text box (an answer box, the helper's, any one-line box) holds
        text not yet sent, or the focused doc editor unsaved edits: the person is mid-message,
        and the dialog waits."""
        box = self.focused
        if isinstance(box, DocEditor):
            return box.edited
        text = box.text if isinstance(box, TextArea) else box.value if isinstance(box, Input) else ""
        return bool(text.strip())

    def prompt_aside(self, event: events.Key) -> bool:
        """A key on the permission dialog that it doesn't keep (PermissionPrompt.KEEPS, a
        character, or its own binding) but the screen beneath binds (Alt+I to interrupt the
        stuck session, Delete, ...) with an action it would run (check_action): whether to dismiss
        it, as Esc does, so the key acts there."""
        prompt = self.screen
        if not isinstance(prompt, PermissionPrompt) or len(self.screen_stack) < 2 \
                or event.key in PermissionPrompt.KEEPS or event.is_printable:
            return False
        if any(event.key in bindings.key_to_bindings for _, bindings in prompt._modal_binding_chain):
            return False   # its own, or its reason box's
        return any(self._check_action_state(b.action, node)
                   for node, bindings in self.screen_stack[-2]._binding_chain
                   for b in bindings.key_to_bindings.get(event.key, ()))

    def prompt_read(self, key: tuple[str, str], thread) -> None:
        """A permission's body and whether it offers a rule, read: the dialog opens now if
        it still may (offer_permission checks again)."""
        self.prompt_reading = None
        if thread is None:   # gone meanwhile
            return
        item = thread[0]
        self.prompt_reads[key] = (item["body"] or "", item["answer"] == OFFERS_RULE)
        self.offer_permission()

    def prompt_answered(self, key: tuple[str, str], answer) -> None:
        """The dialog's answer: through the inbox buttons' own path (deny_or_allow); dismissed,
        it stays hidden while the session stays selected."""
        if answer is None:
            self.prompts_dismissed.add(key[1])
        elif answer != PermissionPrompt.GONE:
            self.deny_or_allow(key, answer["decision"], answer["message"])

    # since you were away (away.py, #223)

    def touched(self, before: datetime | None = None) -> None:
        """A key press, click or scroll (or the start, with before the last input kept): the
        first after a gap (features.away_hours) shows the card of what happened since the
        input before it. The last input kept at most once a minute (INPUT_KEPT), and as the
        app closes."""
        at, before = away.now(), before or self.last_input
        gap = features.away_hours()
        if before is not None and gap and (at - before).total_seconds() >= gap * 3600:
            self.show_away(before, at)
        self.last_input = at
        if self.input_kept is None or (at - self.input_kept).total_seconds() >= INPUT_KEPT:
            self.input_kept = at
            if self.client.remote:   # a request the person never waits on, off the UI thread (#268)
                self.spawn(functools.partial(self.client.note_input, away.stamp(at)), "input")
            else:
                self.client.note_input(away.stamp(at))

    @property
    def main_screen(self) -> Screen:
        """The screen the card is on, under any dialog or full-screen item."""
        return self.screen_stack[0]

    def show_away(self, start: datetime, end: datetime) -> None:
        """The card for start to end, if anything happened; it takes the focus unless a text
        box has it, after the input that brought it, which acts where it was aimed."""
        if not hasattr(self, "items_table") or not self.screen_stack:   # before the widgets exist, or as it shuts down
            return
        self.client.refresh()   # what the store holds now, not the last tick's
        self.away_quiet = self.client.away().get("quiet") or {}
        groups = away.card(self.client.all_items(), self.away_quiet, self.client.running, start, end)
        if not groups:
            return
        self.away_window = (start, end)
        self.away_needs = next((g.lines for g in groups if g.title == away.NEEDS), [])
        self.away_shown = None
        local = lambda t: t.astimezone().strftime("%a %H:%M" if start.date() != end.date() else "%H:%M")
        self.main_screen.query_one("#away-title", Static).update(f" While you were away, {local(start)} to {local(end)}")
        self.main_screen.query_one("#away-card").display = True
        self.paint_away(groups)
        self.call_later(self.focus_away)

    def focus_away(self) -> None:
        card = self.main_screen.query_one("#away", AwayCard)
        if self.away_window is not None and not isinstance(self.focused, (TextArea, Input)) and self.screen is card.screen:
            card.focus()

    def paint_away(self, groups: list | None = None) -> None:
        """The card's lines, read again at each refresh over the same window: a Needs-you line
        dealt with drops out, and the card goes once they all have. Drawn only when they change."""
        if self.away_window is None:
            return
        items = self.client.all_items()
        if self.away_needs and away.dealt_with(self.away_needs, items):
            self.dismiss_away()
            return
        if groups is None:
            groups = away.card(items, self.away_quiet, self.client.running, *self.away_window)
        if not groups:
            self.dismiss_away()
            return
        options = []
        for g in groups:
            options.append(Option(Text(g.title, style="bold #05d9e8"), disabled=True))
            options += [Option(f"  {ln.text}", id=f"{ln.sid}|{ln.ref or ''}") for ln in g.shown()]
            if more := g.more():
                options.append(Option(Text(f"  +{more} more", style="#777777"), disabled=True))
        shown = [(str(o.prompt), o.id) for o in options]
        if shown == self.away_shown:
            return
        self.away_shown = shown
        card = self.main_screen.query_one("#away", AwayCard)
        at = card.highlighted_option.id if card.highlighted_option is not None else None
        card.clear_options()
        card.add_options(options)
        ids = [o.id for o in options]
        index = ids.index(at) if at is not None and at in ids else next((i for i, o in enumerate(options) if not o.disabled), None)
        card.call_after_refresh(setattr, card, "highlighted", index)   # once laid out: before, it takes the first

    def action_dismiss_away(self) -> None:
        if not self.away_woken:
            self.dismiss_away()

    def dismiss_away(self) -> None:
        """The card gone (Esc, its close control, or every Needs-you line dealt with)."""
        if self.away_window is None:
            return
        self.away_window, self.away_needs, self.away_shown = None, [], None
        card = self.main_screen.query_one("#away-card")
        had_focus = self.focused is not None and self.focused in card.query("*")
        card.display = False
        if had_focus:
            self.items_table.focus()

    @on(OptionList.OptionSelected, "#away")
    def away_picked(self, event: OptionList.OptionSelected) -> None:
        """A line of the card picked: its item shown and highlighted in the inbox, or its
        session followed, as the inbox's and the session list's rows do."""
        event.stop()
        sid, ref = (event.option.id or "|").split("|")
        if not sid:
            return
        if ref:
            if self.filter_sid not in (None, sid):
                self.clear_filter()
                self.paint_items()
            self.show_item(sid, ref)
            self.items_table.focus()
        elif any(s["id"] == sid for s in self.sessions):
            self.follow(sid)
            self.session_list.focus()
        else:
            self.notify("That session has gone: nothing to show", severity="warning")

    @property
    def selected(self) -> tuple[str, str | None] | None:
        """The highlighted row: (session id, item ref), or (session id, None) for the session's
        conversation. Setting it restarts the dwell (look), whatever made the selection."""
        return self._selected

    @selected.setter
    def selected(self, value: tuple[str, str | None] | None) -> None:
        if value != getattr(self, "_selected", None):
            self.shown_doc = None   # a module's doc gives way to the next selection
        self._selected = value
        self.look()

    def look(self) -> None:
        """What the person is looking at, the selection on this screen, may have changed: if
        it has, the dwell starts again. One one-shot timer, restarted on each change and none
        while nothing is selected or the terminal has lost focus: a pass over an item, a rest
        shorter than DWELL, or a look away from the window, leaves it as it was (dwelt)."""
        if not self.is_running or not self.screen_stack:   # before the app runs, or as it shuts down
            return
        at = (self._selected if self.app_focus else None, self.screen)
        if at == self.dwelling:
            return
        self.dwelling = at
        self.dwell_gen += 1
        if self.dwell_timer is not None:
            self.dwell_timer.stop()
            self.dwell_timer = None
        if at[0] is not None:
            gen = self.dwell_gen
            # fired on the timer's own task: it waits its turn in the app's queue, behind any key
            # being handled, as a key does
            self.dwell_timer = self.after(DWELL, lambda: self.call_later(self.dwelt, gen))

    def after(self, delay: float, callback: Callable[[], None]):
        """A one-shot timer with stop(), the dwell's (look) or the quiet spell's (hold_cursor):
        a test runs it on a clock of its own."""
        return self.set_timer(delay, callback)

    def watch_app_focus(self) -> None:
        """The terminal window lost focus or got it back (AppBlur, AppFocus): a break in
        looking, and the dwell starts again on return, and the animation rests or runs again
        (pace). A terminal that doesn't report focus never sends either."""
        self.look()
        self.pace()

    def dwelt(self, gen: int) -> None:
        """The selection has been in sight for DWELL without a break: an unseen decision becomes
        seen, whatever selected it (the app's own selection, at startup or once an item goes,
        included), and the tour sees what the person's own selection opens (saw). Only if it
        is still what they look at: the same selection, once the cursors have settled (a
        burst's arrows may have moved them), on the inbox or in the selected item's thread,
        not under a dialog."""
        self.settle()
        if gen != self.dwell_gen or self.selected is None:
            return
        self.dwell_timer = None
        sid, ref = self.selected
        screen = self.screen
        if not (screen is self.screen_stack[0]
                or isinstance(screen, (ThreadView, DocView)) and (screen.sid, screen.ref) == (sid, ref)):
            return
        if self.selected == self.picked:
            self.saw(sid, ref)
        if ref and self.client.remote:   # sent, and what it changed fetched, off the UI thread (#268)
            self.spawn(lambda: self.client.mark_seen(sid, ref) and self.post(lambda: self.seen_landed(gen)), "seen")
        elif ref and self.client.mark_seen(sid, ref):   # a no-op unless it's an unseen decision
            self.seen_shown()

    def seen_landed(self, gen: int) -> None:
        """A seen mark sent through the daemon, and what it changed fetched: shown now, unless
        the selection moved on meanwhile (dwell_gen), when the next refresh shows it instead."""
        if gen != self.dwell_gen or not self.is_running or not self.screen_stack:
            return
        self.client.land()
        self.seen_shown()

    def seen_shown(self) -> None:
        self.paint_sessions()   # its D count
        self.paint_items()   # it keeps its place while selected (ranked), and sinks once left
        self.paint_detail()
        if isinstance(self.screen, (ThreadView, DocView)) and self.screen.is_mounted:
            self.screen.paint()

    @property
    def viewing(self) -> str | None:
        """The session whose conversation the right pane follows, if that row is highlighted."""
        return self.selected[0] if self.selected and self.selected[1] is None else None

    # the hub's sessions and their liveness, as the widgets read them (client.py)

    @property
    def sessions(self) -> list:
        return self.client.sessions

    @property
    def statuses(self) -> dict[str, str]:
        return self.client.statuses

    @property
    def relaunching(self):
        """The sessions a Relaunch is under way for."""
        return self.client.relaunching

    @property
    def contexts(self) -> dict[str, transcript_usage.UsageFollower]:
        """The hub's context followers: in process alone (--local)."""
        return self.hub.contexts

    @property
    def agent_watchers(self) -> dict[str, subagents.AgentWatcher]:
        return self.hub.agent_watchers

    def running(self, sid: str) -> bool:
        return self.client.running(sid)

    def dead(self, sid: str) -> bool:
        return self.client.dead(sid)

    def stale(self, sid: str) -> bool:
        return self.client.stale(sid)

    def sends_now(self, sid: str) -> bool:
        return self.client.sends_now(sid)

    def pending(self, sid: str) -> str | None:
        return self.client.pending(sid)

    def shown_status(self, sid: str) -> str:
        return self.client.shown_status(sid)

    def busy(self, sid: str) -> bool:
        return self.client.busy(sid)

    def heard(self, event: Event) -> None:
        """What the hub says: a notice is a toast; a transcript read that landed repaints;
        the daemon lost or found again is said, and the title bar shows it lost."""
        if event.kind in ("notice", "link"):
            self.notify(event.text, severity=event.severity)
            if self.forking.get(event.sid):   # a Fork of it made, or failed: the oldest under way
                self.forking[event.sid].pop(0)
                was = self.fork_from.get(event.sid)
                if not self.forking[event.sid]:   # none left under way
                    del self.forking[event.sid]
                    self.fork_from.pop(event.sid, None)
                    if self.pressed.pop((event.sid, "fork"), None):
                        self.paint_session_info()
                if event.made:   # made: selected as it shows, as a new session is (#116)
                    self.select_on_show(event.made, was)
        elif event.kind == "landed":
            self.read_landed(event.sid)

    def told(self, done: Done) -> Done:
        """What a command of the hub's did: its notices are toasts here, as this app gave it."""
        for notice in done.notices:
            self.heard(notice)
        return done

    def spawn(self, work, group: str) -> None:
        """The hub's work, on a worker thread, never the UI's."""
        self.run_worker(work, thread=True, group=group, exit_on_error=False)

    def post(self, callback) -> bool:
        """From a worker thread: the hub's callback, on the UI thread. False if the app is
        closing, so it never runs."""
        try:
            self.call_from_thread(callback)
        except RuntimeError:   # the app is closing
            return False
        return True

    def post_soon(self, callback: Callable[[], object]) -> bool:
        """From a job on the lane (on_lane): callback on the UI thread, as post does, but without
        waiting for it to run, so the job behind never waits on the UI thread, which a close
        holds while it waits for the calls under way (on_unmount). In the order posted. False
        if the app is closing, so it never runs. Follows App.call_from_thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return False

        async def run() -> None:
            with self._context():
                callback()

        def said(future) -> None:
            if not future.cancelled() and (error := future.exception()) is not None:
                self.log.error(f"command lane landing: {error!r}")
        try:
            asyncio.run_coroutine_threadsafe(run(), loop).add_done_callback(said)
        except RuntimeError:   # the loop closed meanwhile
            return False
        return True

    def read_landed(self, sid: str) -> None:
        self.paint_sessions()
        self.each_pane("landed", sid)   # a repaint, not a tick: a tick would start another read

    def dot_style(self, s, st: str) -> str:
        """A session's dot: grey when parked, amber when live with a context at or past the size
        a host's session is asked to Compact at (NUDGE_TOKENS), else its status's colour."""
        if s["parked"]:
            return "#777777"
        if st == "live" and (self.client.context_size(s) or 0) >= NUDGE_TOKENS:
            return LARGE_CONTEXT
        return STATUS_STYLE[st]

    def context_cell(self, s) -> Text | str:
        size = self.client.context_size(s)
        return transcript_usage.context_bar(size) if size else ""

    def sweep_eyes(self) -> None:
        """Move the Cylon eye on busy rows without rebuilding the table (SessionList.sweep)."""
        self.eye_frame = self.frame
        self.session_list.sweep(self.eye_frame)

    def coordinators(self) -> set[str]:
        """The coordinator's id, if there is one (#413): the list's head, whatever its order."""
        return {s["id"] for s in self.sessions if is_coordinator(s)}

    def lifeless_sids(self) -> set[str]:
        """The sessions dead and not parked (hub.lifeless), whose rows every pane dims (#252)."""
        return {s["id"] for s in self.sessions if lifeless(self.shown_status(s["id"]), s["parked"])}

    def paint_sessions(self) -> None:
        """Every session: parked ones dimmed, at the foot of the list's room (they fall there
        as they park, and rise as they're unparked: Sink), so the buttons below still reach
        them (Unpark, Forget)."""
        table = self.session_list
        keep, key = table.final_row(), self.current_session()   # in the final order, as the items' (paint_items)
        pending = key != self.sessions_cursor   # the person's move, not yet settled
        blue = self.blue()
        rows, table.eyes = [], {s["id"] for s in self.sessions if self.busy(s["id"]) or s["id"] in blue}
        table.blue = blue
        self.pace()   # a session busy, or none now: the animation runs, or may rest
        keyed = self.pinned_session_keys()
        coords = self.coordinators()   # once a paint
        for s in sorted(self.sessions, key=lambda s: keyed[s["id"]][0]):
            st = self.shown_status(s["id"])
            busy = Text(" " * SessionList.EYE) if s["id"] in table.eyes else Text("")   # the eye's room (sweep)
            dot = Text("●", style=self.dot_style(s, st))
            # the coordinator's name bold (#413): it heads the list (ordering.session_key)
            name = Text(self.display_name(s), style=" ".join(
                w for w, on in (("bold", s["id"] in coords), ("dim", s["parked"])) if on))
            if self.stale(s["id"]):
                name.append(" ⟳", style="bold #ff2a6d")
            queued = Text(str(s["drafts"]), style="bold #05d9e8") if s["drafts"] else ""
            # decisions inform, they don't block: counted, but not blinking like questions
            unseen = Text(str(s["unseen_decisions"]), style=DECISION) if s["unseen_decisions"] else ""
            # a parked session's questions wait for its unpark: dimmed and still, not calling (#210)
            q = (Text(str(s["open_questions"]), style="dim #ffd300" if s["parked"] else "bold #ffd300 blink")
                 if s["open_questions"] else "")
            cells = (name, self.context_cell(s), q, unseen, queued)
            if lifeless(st, s["parked"]):   # dead, not parked: dimmed, its dot kept red (#252)
                cells = faded(cells)
            rows.append((s["id"], (dot, *cells, busy)))   # the eye's room drawn over as it is (sweep)
        # a long name widened its column and pushed ? and D past the pane's edge, scrolled out
        # of sight: it is cut to the room the others leave, at whatever width the pane is (#51)
        fits = table.name_room([cells for _, cells in rows])
        rows = [(k, (first, cut(name, fits), *rest)) for k, (first, name, *rest) in rows]
        # the full name and the synopsis, on hover: a narrow pane cuts the name (#111)
        table.tips = {s["id"]: "\n".join(t for t in (self.display_name(s), s["synopsis"] or "") if t)
                      for s in self.sessions}
        table.tip_again()
        names = table.ordered_columns[1]
        width = min(fits, max([cell_len(self.session_label(1)), *(cells[1].cell_len for _, cells in rows)]))
        label = self.session_label(1, width)   # a narrow pane cuts the name's header, not its marker
        resized = names.auto_width or names.width != width or str(names.label) != label   # shows once rebuilt
        names.auto_width, names.width, names.label = False, width, Text(label)
        cells = dict(rows)
        room = table.scrollable_content_region.height - table.header_height   # above any scrollbar
        # the coordinator stays at the head (#413): never dragged, nor sunk with the parked
        table.draggable = set(cells) - coords
        sunk = ordering.sunk_keys(list(cells), {s["id"] for s in self.sessions if s["parked"]} - coords)
        laid = self.session_sink.lay(self, list(cells), sunk, room)
        rows = [(k, cells[k]) if k else (f"{BLANK}{i}", ("",) * len(table.columns)) for i, k in enumerate(laid)]
        if fill(table, rows, rebuild=resized) and table.row_count:
            # by key: Park and Unpark move the row, and the cursor goes with it. Not the person
            # moving it, so it changes nothing else (settle)
            with table.prevent(DataTable.RowHighlighted):
                table.move_cursor(row=table.get_row_index(key) if key in table.rows
                                  else min(keep, table.row_count - 1), animate=False)
        if not pending:   # where the app put it; the person's move stays theirs to settle
            self.sessions_cursor = self.current_session()
        if self.select_new in table.rows:   # just launched or forked here: the app's pick, not theirs
            sid, picked, self.select_new = self.select_new, self.picked, None
            # not if they've picked another meanwhile, nor under text they're typing (#116)
            if self.selected == self.select_from and not isinstance(self.focused, (TextArea, Input)) \
                    and not self.editing_doc():
                self.follow(sid)
                self.picked = picked   # so no turn of its first run counts as one the person watched (saw)

    display_name = staticmethod(display_name)

    def paint_items(self) -> None:
        """The inbox: active items in inbox order, then the settled, dimmed, sinking there as
        they settle (Sink) once they aren't selected (ranked), then with F the finished. The
        session column shows only where the inbox has every session's items (D31)."""
        table = self.items_table
        # the daemon's version of the sessions and the inbox (RemoteClient.version) where it was,
        # and the app's own state with it: nothing to read, compare or paint (#327). In process
        # (no version) the rows are read and compared, as the store has no stamp
        version = getattr(self.client, "inbox_version", None)   # the sessions' part it reads is in the key itself
        quick = None if version is None else (
            version, self.items_state(), tuple(self.conversation_sids()), frozenset(self.compacting()),
            frozenset(self.lifeless_sids()), tuple(self.session_names().items()), self.cleanse_due is not None and datetime.now(timezone.utc) >= self.cleanse_due)   # listable's clock
        if quick is not None and self.items_painted is not None and not self.repin and self.item_sink.move is None \
                and (self.items_painted[3] == quick or self.arrow_only(quick)):
            self.items_painted = (*self.items_painted[:3], (*quick[:1], self.items_state(), *quick[2:]))
            self.paint_detail()
            return
        names_of = ("pin", "ref", "status", "title") if self.filter_sid else ("pin", "session", "ref", "status", "title")
        # the column in force carries its marker (D97): a sort changed rebuilds the columns
        columns = tuple("" if c == "pin" else f"{c} {m}" if (m := ordering.marker(self.item_sort, c)) else c
                        for c in names_of)
        if tuple(str(c.label) for c in table.ordered_columns) != columns:
            with table.prevent(DataTable.RowHighlighted):
                table.clear(columns=True)
                for name, label in zip(names_of, columns):
                    table.add_column(label, key=name)
        # in the final order, not the frame's: a burst's keys land between frames, so a row that
        # goes falls to the neighbour it has once moves end, as typed slowly (SinkList)
        keep = table.final_row()
        before = [k for k in table.final() if k]   # the rows as they stood, for above_deleted
        rows_out, tips = [], {}
        names = self.session_names()
        found, processing, queued, awaiting = self.client.inbox(self.filter_sid)
        busy = queued | awaiting
        found = self.listable(found, busy)   # a Delete's rows gone already (#234); autocleanse's hidden (#235)
        # why the coordinator flagged each row it did (#413), from the rows as read, for Detail: a
        # flag's change touches its row, so a paint skipped as unchanged leaves these right
        self.flag_whys = {(it["session_id"], it["ref"]): why for it in found if (why := ordering.field(it, "flag_why"))}
        compacting, dead = self.compacting(), self.lifeless_sids()
        every = self.client.all_items() if self.item_sort == ordering.ITEMS_DEFAULT else None
        # all it reads (#268): the same as at the last paint, and nothing moving, shows the same
        read = (every is None, frozenset(processing), frozenset(queued), frozenset(awaiting), frozenset(compacting),
                frozenset(dead), tuple(names.items()), tuple(self.conversation_sids()))
        if quick is None and self.items_painted is not None and (read, self.items_state()) == self.items_painted[0] \
                and same_rows(found, self.items_painted[1]) and (every is None or same_rows(every, self.items_painted[2])) \
                and not self.repin and self.item_sink.move is None:
            self.items_painted = (*self.items_painted[:3], quick)   # read and found the same: stamped as such
            self.paint_detail()
            return
        keyed = self.ranked_keyed(found, processing, busy, names, every)
        key_of = {id(it): key for key, it in keyed}   # each item's row key, made once
        active, settled, finished = bands = ([], [], [])   # by their ranks as shown: a selected item's held
        for key, it in keyed:
            # ordering off: one band, nothing moves between them, but the finished still wait for F
            if self.item_sort or self.show_finished or pinned(it) or standing(it, busy) != "finished":
                bands[self.ranks[key][0]].append(it)
        rows, counts = item_rows([active, settled, finished if self.show_finished else list(filter(pinned, finished))],
                                 names, self.collapsed)
        table.draggable = {key_of[id(it)] for it, nested, _ in rows if nested is None}
        table.followers = {key_of[id(it)] for it, nested, _ in rows if nested == CHILD}
        table.toggles = {key: key in self.collapsed for key in counts}
        sunk = {key_of[id(it)] for it, _, n in rows if n}
        # the session's own conversation, pinned first; unfiltered, every unparked session's, as
        # their items show, named after them, in the session list's order: at the top under the
        # inbox's own order (#236, reversing D193), else under the active items (#192)
        conversations = []
        for conv in [self.filter_sid] if self.filter_sid else self.conversation_sids():
            general = (conv, None) in queued
            cells = ("", names.get(conv, "")[:14] if self.filter_sid else "", Text("💬"),
                     Text("queued", style="bold #05d9e8") if general else "",
                     Text("Conversation" if self.filter_sid else names.get(conv, ""), style="bold"))
            # compacting (dimmed, still selectable: its overlay and stage lines are there, #324) or its
            # session dead, not parked (#252)
            if conv in compacting or conv in dead:
                cells = faded(cells)
            conversations.append((f"{conv}|", cells))
        if self.filter_sid:
            rows_out += conversations
        for it, nested, _ in rows:
            row = key_of[id(it)]
            rows_out.append((row, self.item_cells(it, nested, names, queued, processing, awaiting, busy,
                                                  it["session_id"] in dead)))
            tips[row] = functools.partial(item_tip, it, self.pr_branches) if it["kind"] == "pr" else item_tip(it)
        if len(self.cells_kept) > 2 * len(rows) + 100:   # the rows gone, kept no longer
            self.cells_kept = {k: v for k, v in self.cells_kept.items() if f"{k[0]}|{k[1]}" in tips}
        if not self.filter_sid:   # under the inbox's own order, at the top (#236); else between the active and settled
            at = 0 if self.item_sort == ordering.ITEMS_DEFAULT else \
                next((i for i, (_, _, band) in enumerate(rows) if band), len(rows))
            rows_out[at:at] = conversations
        if self.filter_sid:   # the session column goes: the inbox follows the one session
            rows_out = [(k, cells[:1] + cells[2:]) for k, cells in rows_out]
        cells = dict(rows_out)
        rows_out = [(k, cells[k]) for k in self.item_sink.lay(self, list(cells), sunk) if k]
        table.marked &= {k for k, _ in rows_out}   # a marked item that went is unmarked
        rows_out = [(k, marked(cells) if k in table.marked else cells) for k, cells in rows_out]
        arrow = table.cursor_key()
        pending = arrow != self.items_cursor   # the person's move, its highlight not yet handled
        rebuilt = fill(table, rows_out)
        table.tips = tips
        table.tip_again()
        pending = pending and arrow in table.rows
        # the cursor goes by key, rebuilt or not: items arriving above must not move it, and a
        # selection made without it (following the session already followed) takes it. Except
        # to the person's arrow, which settle selects
        key = arrow if pending else self.selected and f"{self.selected[0]}|{self.selected[1] or ''}"
        with table.prevent(DataTable.RowHighlighted):
            if key in table.rows:
                if key != table.cursor_key():
                    table.move_cursor(row=table.get_row_index(key), animate=False)
            elif rebuilt and table.row_count:
                above = self.above_deleted(before) if arrow in self.deleted else None
                table.move_cursor(row=min(keep, table.row_count - 1) if above is None else above, animate=False)
        # its item went from under Detail's doc editor, not by the person's Delete: held there (#293)
        held = bool(rebuilt and key and key not in table.rows and key not in self.deleted and self.hold_doc_edited(key)) \
            or self.shown_doc is not None and self.editing_doc()   # a doc shown by its path, being edited: kept
        if rebuilt:
            self.deleted = set()
        if not pending:   # where the app put it; an arrow pending stays pending
            self.items_cursor = table.cursor_key()
        if rebuilt and not held and key not in table.rows and table.row_count and (key is None or key != self.peeked):   # its item went: take the one now
            # under the cursor, the list going with it: one current session (D22)
            self.select_row(table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value)
        if not table.row_count and not held and (key is None or key != self.peeked):   # its item (or followed
            self.selected = None   # session) went and none is left: nothing selected
        if self.selected is None and self.box_target is not None:   # nor the box aimed at what went
            self.retarget(move_list=False)
        # stamped (quick): the version says when to read again, no copy of the rows kept to compare
        self.items_painted = ((read, self.items_state()), quick is None and [row_values(r) for r in found],
                              None if every is None or quick is not None else [row_values(r) for r in every],
                              quick and (*quick[:1], self.items_state(), *quick[2:]))
        self.paint_detail()

    def item_cells(self, it, nested, names, queued, processing, awaiting, busy, dead: bool) -> tuple:
        """An inbox row's cells (paint_items), made again only when something they show from
        changes: the item, its place, its session's name, whether it is queued, processing or
        awaiting a reply, or its session dead (#268). Kept as the table holds them
        (plain), so fill finds an unchanged row's cells the very ones it shows."""
        key = (it["session_id"], it["ref"])
        # another session's, in the coordinator's inbox (#413): flagged, its title prefixed with its session's name
        other = bool(self.filter_sid) and key[0] != self.filter_sid
        on = (row_values(it), nested, names.get(key[0], ""), key in queued, key in processing, key in awaiting, dead,
              other)
        if (kept := self.cells_kept.get(key)) is not None and kept[0] == on:
            return kept[1]
        # an unfinished item of any kind with an answer waiting to be sent shows as queued, and one
        # whose answer went with no reply since as processing (D28); neither is stored
        where = standing(it, busy)
        status = it["status"] if where != "active" else "queued" if key in queued \
            else "processing" if key in processing else it["status"]
        style = "dim" if where != "active" else "bold #05d9e8" if status == "queued" \
            else "bold #ffd300" if status == "open" and it["kind"] != "pr" else DECISION if status in UNREAD \
            else "bold #ff2a6d" if status in ("blocked", "waiting", "failed") else MATRIX
        name = names.get(it["session_id"], "")[:14]
        if status == "processing" or key in awaiting and status != "queued":
            # the person spoke last: the ball is in the session's court until it replies. A
            # finished item keeps its status, with the hourglass
            shown = Text(status if status == "processing" else f"⏳ {status}", style="dim")
            title = titled(it, "dim")
        elif it["kind"] == "agent" and status == "running" and ordering.field(it, "quiet_at"):
            shown, title = Text("quiet", style=QUIET_AGENT), titled(it, "")
        else:
            shown, title = Text(status, style=style), titled(it, "dim" if where != "active" else "")
        if (fresh := ordering.field(it, "new_replies")) and status not in ("queued", "processing") \
                and key not in awaiting:   # a doc's replies the person hasn't seen (store._said)
            shown = Text(f"{fresh} new", style=DECISION)
        pin = Text(PIN) if pinned(it) else Text(UNPINNED, style="dim")
        if other:
            title = Text.assemble((f"{names.get(key[0], '') or key[0][:8]}: ", "bold"), title)
        if nested is None:
            cells = (pin, name, ref_text(it, dim=where != "active"), shown, title)
        elif nested == CHILD:   # under its parent, as a subagent is under its session's name
            cells = (pin, "", ref_text(it, child=True), shown, titled(it, "dim"))
        else:   # a subagent, tucked under its session's name
            cells = (pin, name if nested == 0 else "", ref_text(it, child=True), shown, titled(it, "dim"))
        # dimmed, its session dead and not parked (#252); a compacting one's show as ever (#383)
        if dead:
            cells = faded(cells)
        cells = tuple(plain(c) for c in cells)
        self.cells_kept[key] = (on, cells)
        return cells

    flag_whys: dict = {}   # (session, ref): why the coordinator flagged it, as paint_items last read (#413)

    SELECTION_STATE = (4, 5, 15, 16)   # items_state's selected, pin, cursor_key and items_cursor

    def arrow_only(self, quick: tuple) -> bool:
        """Whether all that moved since the last paint_items is the selection, to a row shown,
        the cursor on it, and the inbox would look the same: the item it left already at the rank it sorts to, its
        pin let go changing nothing, and autocleanse not hiding it now it's left. Then nothing is
        sorted or compared again, the new selection pinned at its rank as shown: at 4,000 items
        an arrow's re-sort took 300 ms (#327)."""
        kept = self.items_painted[3]
        if kept is None or quick[:1] + quick[2:] != kept[:1] + kept[2:]:
            return False
        mask = lambda state: tuple(v for i, v in enumerate(state) if i not in self.SELECTION_STATE)
        if mask(quick[1]) != mask(kept[1]):
            return False
        new = self.selected and f"{self.selected[0]}|{self.selected[1] or ''}"
        if not new or self.items_table.cursor_key() != new:   # the cursor on it, as an arrow leaves it
            return False
        if self.pin is not None and self.pin[0] != new and self.pin[0] in self.ranks:
            ranks, tokens = self.true_ranks
            if (ranks.get(self.pin[0]), tokens.get(self.pin[0])) != (self.pin[1], self.pin[2]):
                return False   # it sorts elsewhere now it's let go: painted where it goes
            sid, ref = self.pin[0].split("|")
            it = self.client.item(sid, ref) if self.autocleanse and not self.show_finished else None
            sets = getattr(self.client, "sets", None) or self.client.inbox(self.filter_sid)
            if it is not None and self.completed_hidden(it, sets.queued | sets.awaiting, datetime.now(timezone.utc)):
                return False   # autocleanse hides it now the selection has moved on
        key = self.selected[1] and new
        self.pin = (key, self.ranks[key], self.rank_tokens[key]) if key in self.ranks else None
        return True

    def items_state(self) -> tuple:
        """The app's own state paint_items reads, or leaves behind it (the rows, the cursor):
        with what it read from the hub, what tells a paint that would change nothing (#268)."""
        table = self.items_table
        return (self.filter_sid, self.item_sort, self.show_finished, self.autocleanse, self.selected, self.pin,
                self.peeked, frozenset(self.collapsed), frozenset(self.going), frozenset(table.marked), frozenset(self.deleted),
                tuple(self.brought_back.items()), self.item_sink.sunk is None,
                tuple(str(c.label) for c in table.ordered_columns), tuple(table.keys()), table.cursor_key(),
                self.items_cursor)

    def above_deleted(self, before: list[str]) -> int | None:
        """Delete took the highlighted row: the row the highlight goes to, the one immediately
        above the topmost row it took (or the nearest above that's still shown), or with none
        above the first. Not the row that slid into the highlighted one's place, which with
        several marked was a row below them all. None if it took no row shown before."""
        table = self.items_table
        took = [i for i, k in enumerate(before) if k in self.deleted and k not in table.rows]
        if not took:
            return None
        return next((table.get_row_index(k) for k in reversed(before[:took[0]]) if k in table.rows), 0)

    def completed_hidden(self, item, busy, at: datetime) -> bool:
        """Whether autocleanse hides an item (#235): completed and settled at least
        self.autocleanse minutes before `at`, by its updated_at, the store's only time for its
        last change (its status settling, or a later edit). Never the selected item, which
        stays under the cursor until the selection moves on."""
        if not completed(item, busy) or standing(item, busy) != "settled":   # a finished one: Alt+V's already
            return False
        if self.selected and self.selected[1] and (item["session_id"], item["ref"]) == tuple(self.selected[:2]) \
                and item_key(item) != self.peeked:   # one search showed hidden stays hidden (#273)
            return False
        return at >= self.hides_at(item, busy, checked=True)

    def hides_at(self, item, busy, checked: bool = False) -> datetime | None:
        """When autocleanse hides a completed, settled item: self.autocleanse minutes after its
        updated_at, or its bringing back. None for one it never hides (unfinished, or finished
        and shown with F). checked: completed_hidden has made those checks already."""
        if not checked and (not completed(item, busy) or standing(item, busy) != "settled"):
            return None
        since = max(datetime.fromisoformat(item["updated_at"]), self.brought_back.get(item_key(item), datetime.min.replace(tzinfo=timezone.utc)))
        return since + timedelta(minutes=self.autocleanse)

    def ranked(self, items, processing, busy=frozenset()) -> list:
        """Items in inbox order (ranked_keyed)."""
        return [it for _, it in self.ranked_keyed(items, processing, busy)]

    def ranked_keyed(self, items, processing, busy=frozenset(), names=None, every=None) -> list[tuple[str, dict]]:
        """Items in the inbox's order (ordering.item_key: the sort in force, inbox_rank by
        default, the person's order inside it), but for the selected item, pinned: it keeps the
        rank it was shown with when it was selected, so its own change (a decision seen, a
        question answered, a task done) never moves it under the person. It re-sorts once the
        selection moves on, and a settled item then sinks (Sink). The exceptions are the person's
        own explicit acts, Delete closing or Ctrl+R reopening (close) and a permission answered
        (answer_permission): it goes at once (D33), and is pinned where it went. self.ranks keeps each item's rank as shown: the next pin's, and what has
        somewhere to go (paint_items). No two items share a rank (store.inbox_rank, ties by id), so
        the order needs no tie-break of its own (#70). every: client.all_items(), if read already."""
        key = self.selected and self.selected[1] and f"{self.selected[0]}|{self.selected[1]}"
        if self.pin is None or self.pin[0] != key:
            self.pin = (key, self.ranks[key], self.rank_tokens[key]) if key in self.ranks else None
        keyed, found, arranged = self.arrangement(items, processing, busy, names, every)
        ranks = {key: arranged[key] for key in found}
        tokens = {key: token for key, (_, token) in found.items()}
        if self.pin and self.pin[0] in ranks:
            key = self.pin[0]
            if key in self.repin:   # Delete, Ctrl+R or a permission answered: at once, and held there
                self.pin = (key, ranks[key], tokens[key])
            else:
                ranks[key], tokens[key] = self.pin[1], self.pin[2]
        self.repin = set()
        self.ranks, self.rank_tokens = ranks, tokens
        self.true_ranks = ({key: arranged[key] for key in found}, {key: token for key, (_, token) in found.items()})   # unpinned (arrow_only)
        return sorted(keyed, key=lambda pair: ranks[pair[0]])

    def arrangement(self, items, processing, busy, names, every=None, stamp=None):
        """The items' inbox order before any pin (ranked_keyed): each (row key, item), its sort
        key, and its rank. Pure but for its caches, so a worker can make it (prepare_items):
        kept for the inbox's version (RemoteClient.inbox_version) and all else it reads, the
        sort made once for each version, not at each arrow or tick (#327)."""
        stamp = stamp or self.arrangement_stamp(processing, busy, names)
        if stamp is not None:   # the very rows asked for: autocleanse and a Delete under way leave some out (listable)
            stamp = (*stamp, tuple(map(id, items)))
        kept = self.arranged
        if stamp is not None and kept is not None and kept[0] == stamp:
            return kept[1]
        keyed = [(item_key(it), it) for it in items]   # (row key, item): each key made once
        found = {key: self.sort_key(it, processing, busy, names) for key, it in keyed}
        everything = found
        if self.item_sort == ordering.ITEMS_DEFAULT:   # ranks from the whole list's placed rows (arrange)
            everything = {item_key(it): self.sort_key(it, processing, busy, names)
                          for it in (self.client.all_items() if every is None else every)} | found
        if len(self.sort_keys) > 2 * len(everything) + 100:   # the items gone, or their old states
            self.sort_keys = {}
        out = (keyed, found, ordering.arrange(self.item_sort, everything))
        if stamp is not None:
            self.arranged = (stamp, out)
        return out

    def prepare_items(self) -> bool:
        """The tick, the daemon's inbox moved since it was last sorted: its rows read, filtered
        and sorted (arrangement) on a worker, off the UI thread, then painted on it as the
        result lands (items_prepared), the sort kept for that version. Whether a worker has it;
        False in process or synchronous (a test's client), where the tick paints at once. Input
        never waits on it: a key's paint (settle) sorts on the loop as it always has (#312)."""
        if not self.client.remote or getattr(self.client, "synchronous", True):
            return False
        version = self.client.inbox_version
        if self.arranged is not None and self.arranged[0][0] == version:
            return False   # sorted for this version already: the paint is the loop's, and short
        if self.preparing == version:
            return True
        self.preparing = version

        def work() -> None:
            try:
                found, processing, queued, awaiting = self.client.inbox(self.filter_sid)
                busy = queued | awaiting
                every = self.client.all_items() if self.item_sort == ordering.ITEMS_DEFAULT else None
                self.arrangement(self.listable(found, busy), processing, busy, self.session_names(), every)
            finally:   # landed or failed, the paint follows (and sorts on the loop if it must)
                self.post(functools.partial(self.items_prepared, version))
        self.spawn(work, "prepare")
        return True

    def items_prepared(self, version: int) -> None:
        """prepare_items' sort landed: the inbox painted, unless the version has moved on since
        (the next tick sorts that one) or a key is landing (whose own paint has done it)."""
        if self.preparing == version:
            self.preparing = None
        if version == self.client.inbox_version and self.screen_stack and not self.landing:
            self.paint_items()

    def arrangement_stamp(self, processing, busy, names) -> tuple | None:
        """What arrangement's answer is kept for: None in process, where the store has no version."""
        version = getattr(self.client, "inbox_version", None)
        return None if version is None else (version, self.filter_sid, self.item_sort, self.show_finished,
                                              self.autocleanse, frozenset(self.going), frozenset(processing),
                                              frozenset(busy), tuple(sorted((names or {}).items())))

    def sort_key(self, it, processing, busy, names) -> tuple[tuple, str]:
        """ordering.item_key under the sort in force, made once for an item as it stands: kept
        on all it reads (store.inbox_rank's and ordering.keyed's fields, whether the item is
        processing or busy, its session's name), not made again for each item each second (#268)."""
        at = (it["session_id"], it["ref"])
        on = (self.item_sort, *at, it["id"], it["kind"], it["status"], it["dismissed"], it["updated_at"],
              it["title"], ordering.field(it, "pos_group"), ordering.field(it, "pos"), at in processing,
              at in busy, (names or {}).get(at[0]))
        if (got := self.sort_keys.get(on)) is None:
            got = self.sort_keys[on] = ordering.item_key(self.item_sort, it, processing, busy, names)
        return got

    def conversation_sids(self) -> list[str]:
        """The sessions whose conversation rows the unfiltered inbox shows: the unparked, whose
        items it shows (client.inbox), in the session list's order; one not laid there yet last."""
        unparked = [s["id"] for s in self.sessions if not s["parked"]]
        listed = [k for k in self.session_list.final() if k in unparked]
        return listed + [k for k in unparked if k not in listed]

    def session_names(self) -> dict[str, str]:
        return {s["id"]: s["name"] or short(s["id"]) for s in self.sessions}

    def session_keys(self) -> dict[str, tuple]:
        """Each session's sort key and group (ordering.session_key), by id."""
        ctx = ordering.parse(self.session_sort)[0] == "ctx"   # the size only where it sorts
        return {s["id"]: ordering.session_key(self.session_sort, s, self.running(s["id"]), at, display_name(s),
                                              self.client.context_size(s) if ctx else None)
                for at, s in enumerate(self.sessions)}

    def pinned_session_keys(self) -> dict[str, tuple]:
        """session_keys, but for the selected session, pinned (D113) as ranked_keyed pins the
        selected item: it keeps the key it was shown with when selected, and re-sorts once
        the selection leaves it. A drop the person makes (drop_row) moves it at once."""
        keyed = self.session_keys()
        key = self.current_session()
        if self.session_pin is None or self.session_pin[0] != key:
            self.session_pin = (key, self.session_ranks[key]) if key in self.session_ranks else None
        if self.session_sort and self.session_pin and self.session_pin[0] in keyed:   # off: activity moves nothing
            sid = self.session_pin[0]
            parked = keyed[sid][0][1][0]   # every sort's value leads with parked (ordering.session_key)
            held = self.session_pin[1]
            if sid in self.session_repin:
                self.session_pin = (sid, keyed[sid][0])
            elif held[1][0] == parked:   # Park and Unpark are the person's: those move it at once
                keyed[sid] = (held, f"{self.session_sort}|{held[1]!r}")
            else:
                self.session_pin = (sid, keyed[sid][0])
        self.session_repin = set()
        self.session_ranks = {sid: k for sid, (k, _) in keyed.items()}
        self.session_tokens = {sid: t for sid, (_, t) in keyed.items()}
        return keyed

    def kept_sort(self, which: str) -> str:
        """A list's sort as this TUI last left it, else its default."""
        spec = self.client.setting(ordering.SORT_KEYS[which])
        return spec if spec in ordering.SPECS[which] else ordering.DEFAULTS[which]

    def set_sort(self, which: str, spec: str) -> None:
        """A list's sort changed (a header clicked, or a drag across groups turned it off): kept
        for this TUI's next start. The selected item's held place is let go, as it was held in
        the old sort's terms."""
        if which == "items":
            self.item_sort, self.pin, self.ranks, self.rank_tokens = spec, None, {}, {}
        else:
            self.session_sort, self.session_pin, self.session_ranks = spec, None, {}
            self.paint_session_header()
        self.client.set_setting(ordering.SORT_KEYS[which], spec)

    def paint_session_header(self) -> None:
        """The session list's column in force carries its marker (D97): the dot's header is its marker alone."""
        table, changed = self.session_list, False
        for i, col in enumerate(table.ordered_columns[:len(SESSION_LABELS)]):
            want = self.session_label(i)
            if str(col.label) != want:
                col.label, changed = Text(want), True
                # its widest cell or its label, now: a marker gone narrows it again
                col.content_width = max([col.label.cell_len, *map(cell_width, table.get_column(col.key))])
        if changed:
            table._clear_caches()
            table.refresh()

    def session_label(self, i: int, room: int | None = None) -> str:
        """The session list's i-th header, with its marker if its sort is in force, cut to
        `room` cells by its name, never its marker."""
        label, mark = SESSION_LABELS[i], ordering.marker(self.session_sort, ordering.SESSION_COLUMNS[i])
        if not (label and mark):
            return label or mark
        if room is not None and len(label) + 2 > room:
            label = cut(Text(label), room - 2).plain
        return f"{label} {mark}"

    @on(DataTable.HeaderSelected)
    def sort_by(self, event: DataTable.HeaderSelected) -> None:
        """A column's header clicked: each list's sorts cycle (ordering.next_item_sort,
        ordering.next_session_sort)."""
        event.stop()
        self.settle()
        if event.data_table is self.items_table and event.column_key.value == "pin":
            return   # the pin column: no sort of its own
        if event.data_table is self.items_table:
            self.set_sort("items", ordering.next_item_sort(self.item_sort, event.column_key.value))
            self.paint_items()
        elif event.data_table is self.session_list and event.column_index < len(ordering.SESSION_COLUMNS):
            self.set_sort("sessions", ordering.next_session_sort(self.session_sort,
                                                                 ordering.SESSION_COLUMNS[event.column_index]))
            self.paint_sessions()

    def drop_row(self, table, moved: str, before: str | None, after: str | None) -> None:
        """A row dragged, or moved by Alt+Up or Alt+Down, before or after another
        (ordering.drop): within its group the sort stays and the group takes the new order;
        across groups ordering goes off, and every row takes the order as it now shows."""
        self.settle()
        if table is self.items_table:
            _, processing, queued, awaiting = self.client.inbox(self.filter_sid)
            names = self.session_names()
            raw = {item_key(it): ordering.item_key(self.item_sort, it, processing, queued | awaiting, names)
                   for it in self.client.all_items()}
            arranged = ordering.arrange(self.item_sort, raw)
            keyed = {k: (arranged[k], token) for k, (_, token) in raw.items()}
            shown = {k: (self.ranks[k], self.rank_tokens[k]) for k in self.ranks}
        else:
            keyed = self.session_keys()
            shown = {k: (self.session_ranks[k], self.session_tokens[k]) for k in self.session_ranks}
        own = {k: token for k, (_, token) in keyed.items()}   # each row's group now, to place it in
        # the order as it shows: the selected row where its pin holds it, not where it would go
        keyed.update({k: v for k, v in shown.items() if k in keyed})
        if moved not in keyed or (before or after) not in keyed:   # gone meanwhile
            return
        order = sorted(keyed, key=lambda k: keyed[k][0])
        group, new = ordering.drop(order, {k: v[1] for k, v in keyed.items()}, moved, before, after,
                                   shown=[k for k, _, _ in table.units()],
                                   foot={s["id"] for s in self.sessions if s["parked"]} - self.coordinators()
                                   if table is self.session_list
                                   else frozenset())
        if not new:
            return
        which = "items" if table is self.items_table else "sessions"
        across = group is None
        if which == "items":   # each placed with its own group now: under Status *, its tier (arrange)
            call = functools.partial(self.client.reorder_items, ordering.MANUAL if across else group,
                                     [tuple(k.split("|", 1)) + (() if across else (own[k],)) for k in new])
        else:
            call = functools.partial(self.client.reorder_sessions, ordering.MANUAL if across else group, new)
        if not self.client.remote or getattr(self.client, "synchronous", True):
            # at once, the store's own: failed, nothing written, the sort and every row as they
            # were (sent_landed says why)
            self.send_off(call, lambda _: self.dropped_row(which, across, new))
            return
        # through the daemon (#391): every row placed now (expect), so a second move reads this
        # one, and the order written on the lane; failed, the rows as fetched again and the sort
        # back on (sent_landed says why)
        token = ordering.MANUAL if across else group
        if which == "items":
            tokens = [self.client.expect(*k.split("|", 1), pos=i, pos_group=token if across else own[k])
                      for i, k in enumerate(new)]
            let_go = self.client.expected
        else:
            tokens = [self.client.expect_session(k, pos=i, pos_group=token) for i, k in enumerate(new)]
            let_go = self.client.expected_session
        if across:   # the sort before the first of the drags across under way, kept to put back
            pending = self.drops_across.setdefault(which, {"was": self.item_sort if which == "items"
                                                           else self.session_sort, "pending": 0, "ok": False})
            pending["pending"] += 1
        self.dropped_row(which, across, new)

        def ended(ok: bool) -> None:   # landed or failed, one of them each
            if not across:
                return
            pending = self.drops_across[which]
            pending["ok"] = pending["ok"] or ok
            pending["pending"] -= 1
            if not pending["pending"]:   # the last of them: if none was written, the sort back on
                del self.drops_across[which]
                if not pending["ok"]:
                    self.set_sort(which, pending["was"])
        self.send_off(call, lambda _: ended(True), failed=lambda: ended(False),
                      settled=lambda: [let_go(t) for t in tokens], shown=True)

    def dropped_row(self, which: str, across: bool, new: list[str]) -> None:
        """drop_row's order written: the rows it placed painted there."""
        if across:   # the places are written: only now is ordering off
            self.set_sort(which, "")
        # the person's own act: every row it placed goes at once. The selected row, if one,
        # stays held in the group it shows in, at its new place there (its own key may be
        # another group's by now: ranked_keyed's pin, pinned_session_keys')
        pin, repin = (self.pin, self.repin) if which == "items" else (self.session_pin, self.session_repin)
        if not across and pin and pin[0] in new and not (which == "items" and self.item_sort == ordering.ITEMS_DEFAULT):
            band, value, *_ = pin[1]
            held = (pin[0], (band, value, 1, new.index(pin[0])), *pin[2:])
            if which == "items":
                self.pin = held
            else:
                self.session_pin = held
        # (under Status * it is placed with its tier now, where it was dropped: it goes at once)
        held = pin and not across and pin[0] in new and not (which == "items" and self.item_sort == ordering.ITEMS_DEFAULT)
        repin.update(k for k in new if not (held and k == pin[0]))
        self.paint_items() if which == "items" else self.paint_sessions()

    def keep_unsent(self, box, old, new) -> None:
        """Park what's typed for the old target and bring back what was typed for the new one."""
        if old == new:
            return
        if old is not None:
            self.kept.keep(old, box.text)
        text = self.kept.take(new) if new is not None else ""
        if box.text != text:
            box.text = text   # which puts the cursor at the start: carry on typing at the end
            box.move_cursor(box.document.end)

    @property
    def unsent(self) -> dict[tuple, str]:
        return self.kept.texts

    def retarget(self, move_list: bool = True) -> None:
        """The answer box follows what the pane shows, and the session list's highlight its
        session (unless move_list is False). Called on the person's selections only, never
        from the refresh tick, so text being typed is never swapped under them."""
        if move_list:
            self.highlight_session(self.focus_sid())
        self.paint_sendbar()
        if boxed(self.screen):   # which holds its item's text itself
            return
        target = self.selected
        self.keep_unsent(self.answer, self.box_target, target)
        self.box_target = target
        self.paint_quote()

    def item_blocks(self, sid: str, ref: str, session_name: str = "") -> tuple[list[tuple[str, str]], bool]:
        """An item's thread (thread_blocks), and for a subagent's, under it, the subagent's own
        conversation, followed live (Hub.agent_conversation). Whether it has one."""
        agent = self.client.agent_conversation(sid, ref)
        return thread_blocks(self.client.thread(sid, ref), session_name) + (agent or []), agent is not None

    def selected_doc(self):
        """The selected item, if it's a doc."""
        item = self.selected and self.selected[1] and self.client.item(*self.selected)
        return item if item and item["kind"] == "doc" else None

    def grant_doc(self, sid: str, ref: str) -> tuple[str, str] | None:
        """A doc item's file (as its session posted it) and title, granted to the editor opening
        on it (client.grant_doc): still read and saved once the item goes with its session
        (#293). None if it couldn't be granted (gone already, the daemon unreachable)."""
        try:
            path = self.client.grant_doc(sid, ref).get("path")
            item = self.client.item(sid, ref)
        except Exception:   # gone meanwhile (KeyError in process): nothing granted
            return None
        return (path, item["title"]) if path and item is not None else None

    def show_doc(self, path: str, title: str) -> None:
        """A module's doc in the Detail pane (api.Context.show_doc), read through the client
        from under a doc root (/docs), in place of what's selected until the selection moves:
        as a doc item shows, with no answer box."""
        self.shown_doc = (path, title)
        self.items_table.show_cursor = False   # picked elsewhere: a click on the inbox's row is a fresh pick (#281)
        self.each_pane("showing", None, None)   # no item in Detail: the PRs pane's highlight hidden too (#305),
        # the doc's own pane's lit on it (Context.shown_doc), a pick's or Keep editing's (#309)
        self.paint_sendbar()
        self.paint_detail()

    def action_search(self, typed: str = "") -> None:
        """The search popover over the inbox (SearchItems, #273), typed already holding what
        opened it: the selected session's items, or every session's with none selected."""
        if self.screen is not self.screen_stack[0]:
            return
        self.settle()
        names = self.session_names()
        title = f"Search {names.get(self.filter_sid, self.filter_sid)}" if self.filter_sid else "Search all sessions"
        pane = self.query_one("#items-pane")
        self.push_screen(SearchItems(title, self.search_pool(), None if self.filter_sid else names, typed,
                                     self.search_hidden, pane.region), self.searched)

    def search_pool(self) -> list[tuple]:
        """What search looks through: the scope's items, each with whether the inbox hides it
        now (inbox_shows): a finished one with F off, one autocleanse hid, a parked session's."""
        sid = self.filter_sid
        _, _, queued, awaiting = inbox = self.client.inbox(sid)
        items = inbox.items if sid else self.client.all_items()
        shows = self.inbox_shows(inbox.items, queued | awaiting)
        return [(it, item_key(it) not in shows) for it in items]

    def inbox_shows(self, found, busy) -> set[str]:
        """The keys of the items the inbox lists now, a collapsed parent's children counted
        (paint_items' filter): not being deleted, not hidden by autocleanse, and not finished
        unless pinned or F shows the finished."""
        found = self.listable(found, busy)
        return {item_key(it) for it in found
                if self.show_finished or pinned(it) or standing(it, busy) != "finished"}

    def listable(self, found, busy) -> list:
        """The items paint_items starts from: those of a Delete under way gone (#234), and, F
        off, those autocleanse hides (#235)."""
        if self.going:
            found = [it for it in found if item_key(it) not in self.going]
        self.cleanse_due = None
        if self.autocleanse and not self.show_finished:
            at, held = datetime.now(timezone.utc), under_way_parents(found, busy)
            found = [it for it in found if item_key(it) in held or not self.completed_hidden(it, busy, at)]
            # when the next one shown goes: the stamped paint (paint_items) reads again then, not before (#327)
            # those still to come: a row past its time but kept (the one selected) waits for the selection to move
            self.cleanse_due = min((due for it in found if item_key(it) not in held
                                    and (due := self.hides_at(it, busy)) is not None and due > at), default=None)
        return found

    def searched(self, picked: tuple[str, str] | None) -> None:
        """The search popover closed: its pick gone to (go_to_item), and focus on the inbox."""
        self.items_table.focus()
        if picked is not None:
            self.go_to_item(*picked)

    def action_go_to_item(self, sid: str, ref: str) -> None:
        """A click on an item's id in Detail (clickable_ids, #274): the item gone to, as a
        search's pick goes."""
        self.go_to_item(sid, ref)

    def go_to_item(self, sid: str, ref: str) -> None:
        """An item gone to (#273, #274): one the inbox shows highlighted there, scrolled to, and in
        Detail, as a click on its row; its parents' children shown if they were hidden. One
        it hides shown in Detail alone, the inbox unchanged, Detail saying it's hidden."""
        item = self.client.item(sid, ref)
        if item is None:
            self.notify(f"{ref} has gone", severity="warning")
            return
        key, table = item_key(item), self.items_table
        _, _, queued, awaiting = inbox = self.client.inbox(self.filter_sid)
        if key in self.inbox_shows(inbox.items, queued | awaiting):
            parent, seen = parent_of(item), set()
            while parent and (up := f"{sid}|{parent}") not in seen:   # under a collapsed parent: shown
                seen.add(up)
                self.collapsed.discard(up)
                parent = parent_of(above) if (above := self.client.item(sid, parent)) is not None else None
            self.paint_items()
        if key in table.rows:
            self.peeked = None
            self.show_item(sid, ref)
            self.paint_items()
            return
        self.peeked = key
        table.show_cursor = False
        self.select_row(key)
        self.paint_items()
        self.paint_sendbar()

    def show_item(self, sid: str, ref: str) -> None:
        """A module's pick of an item (api.Context.show_item, the PRs pane's row that is one):
        shown in Detail with its thread and answer box, and highlighted in the inbox if listed
        there (one autocleanse hid back in sight, as selected); if not, the inbox's highlight hidden, not left on another item (#148).
        A compacting session's as any other (#383)."""
        key, table = f"{sid}|{ref}", self.items_table
        hidden = key not in table.rows and self.client.item(sid, ref) is not None
        self.peeked = None
        if hidden:   # autocleanse hid it (a Landed line, a merged PR): selected, it's back (#235)
            self.select_row(key)
            self.paint_items()
        if key in table.rows:
            with table.prevent(DataTable.RowHighlighted):
                table.move_cursor(row=table.get_row_index(key), animate=False)
            self.items_cursor = key
        table.show_cursor = key in table.rows
        self.select_row(key)
        self.paint_sendbar()

    def unselect(self, note: str) -> None:
        """A module's pick of something that isn't an item (api.Context.unselect, a PR no
        session made): nothing selected, the inbox's highlight hidden, and Detail saying why."""
        doc, self.shown_doc = self.shown_doc, None
        self.items_table.show_cursor = False
        if self.selected is not None:
            self.selected = None
            self.retarget()
            self.each_pane("showing", None, None)
        elif doc is not None:   # a decision shown with nothing selected: its pane's highlight hidden too (#281)
            self.each_pane("showing", None, None)
        self.detail_note = note
        self.paint_detail()
        self.paint_sendbar()

    def pick_item(self, key: str) -> None:
        """The inbox's hidden highlight brought back on its row by the person (ItemList): that
        row selected, as a move onto it would."""
        table = self.items_table
        table.show_cursor = True
        self.items_cursor = key
        self.select_row(key)
        self.picked = self.selected
        self.paint_items()

    def open_doc(self, path: str, title: str) -> None:
        """A module's doc full screen (api.Context.open_doc), as Enter opens a doc item."""
        self.push_screen(DocView(file=(path, title)))

    def module_ctx(self, mid: str) -> api.Context:
        """The context a module's pane is made with: the app's, with its own routes (call)."""
        return dataclasses.replace(self.ctx, call=functools.partial(self.client.call_module, mid),
                                   show_doc=self.show_doc, open_doc=self.open_doc, relayout=self.fit_compact,
                                   shown_doc=lambda: self.shown_doc[0] if self.shown_doc else None,
                                   show_item=self.show_item, unselect=self.unselect, send=self.module_send, setting=self.client.setting,
                                   set_pr_branches=self.set_pr_branches,
                                   set_setting=self.client.set_setting,
                                   confirm=lambda prompt, then: self.push_screen(Confirm(prompt), then),
                                   ask=lambda prompt, offered, then: self.push_screen(Ask(prompt, offered), then))

    def set_pr_branches(self, branches: dict[str, str]) -> None:
        """The PRs pane's branches for each PR it lists (api.Context.set_pr_branches): the inbox's
        PR rows read them as they hover, the one under a still pointer at once."""
        self.pr_branches.clear()
        self.pr_branches.update(branches)
        self.items_table.tip_again()

    def module_send(self, sid: str, ref: str | None, text: str) -> None:
        """A module's text sent to a session (api.Context.send), as an answer goes: queued or
        at once by its mode, and said as the send bar says it."""
        self.send_off(lambda: self.client.submit((sid, ref), text))

    def doc_sends_now(self, sid: str) -> bool:
        """Whether a doc item of this session's saves on Ctrl+Enter in its editor: its
        session's send mode, as an answer's (DocEditor)."""
        s = next((x for x in self.sessions if x["id"] == sid), None)
        return s is not None and (mode(s) == "immediate" or self.sends_now(sid))

    def detail_doc_sends_now(self) -> bool:
        """Detail's doc: a doc item's by its session's mode; a module's doc, no session's, Queued."""
        return self.shown_doc is None and self.selected_doc() is not None and self.doc_sends_now(self.selected[0])

    @on(Transcript.DocClicked)
    def edit_detail(self, event: Transcript.DocClicked) -> None:
        """A click on Detail's doc: the editor opens there, in the thread's place (split) or as
        a tab (tabbed), and a doc item's next comment quotes the block clicked."""
        if event.view is self.detail:
            self.doc_clicked(event, self.detail_editor)

    def doc_clicked(self, event: Transcript.DocClicked, editor: "DocEditor") -> None:
        """A click on a doc, in Detail or full screen: its editor opens there, in the thread's
        place (split) or as a tab (tabbed), and a doc item's next comment quotes the block clicked."""
        if event.view.screen is not self.screen:   # a double-click's first, reaching it once that went full screen
            return
        panes, doc, _ = self.doc_here()
        line = event.view.line_at(event.row)
        target = (doc["session_id"], doc["ref"]) if doc is not None else None
        before = ClickOpened(editor, time.monotonic(), event.at, target, self.doc_quotes.get(target), panes,
                             panes.tab if panes is not None else None)
        closed = editor.key is None
        if closed:   # a module's doc, shown in Detail, is gone back to by its path and title (leaving)
            editor.came = self.shown_doc if editor is self.detail_editor else None
        if doc is not None and line is not None:
            md = next((md for who, md in event.view.blocks if who == "doc"), "")
            self.doc_quotes[(doc["session_id"], doc["ref"])] = quote_of(md, line)
            self.paint_quote()
        editor.open_at(event.row)
        self.click_opened = before if closed and editor.key is not None and event.at is not None else None
        if doc is not None and editor.key is not None and self.doc_layout == TABBED:
            panes.tab = EDITOR_TAB
        self.repaint_doc()

    def save_doc(self, path: str, text: str, mtime: int | None, then: Callable[[], None] | None = None,
                 force: bool = False, failed: Callable[[], None] | None = None,
                 editor: "DocEditor | None" = None) -> None:
        """A doc's buffer saved through the daemon (client.write_doc, POST /docs/write) against
        mtime, the file's when its text was read. Saved: every editor on it and every view of it
        shows the new text at once, the panes are told (doc_written), and `then` runs. The file
        changed since: Overwrite (saved with force), Reload (the file's text replaces the
        buffer, the edits lost) or Cancel. Gone: written anew, or not. Refused (outside what
        may be written, or the filesystem refusing it): said in a prompt, path and reason.
        `failed` runs when it ends unsaved with the edits kept (Cancel, or refused). Written on
        the command lane (send_off, #391), the editor open meanwhile: what's typed while it saves
        stays in the buffer (doc_written's since: editor, the one saving, and the edits kept as
        the save was asked), and a save that fails keeps it all and says so.

        One save of a doc at a time (#391 review): asked while one is under way or its prompt is
        open, it waits, the newest of those asked meanwhile replacing the rest (their `then`s and
        `failed`s kept), and goes once that one ends, from what it wrote; an Overwrite writes the
        newest text. Older text is never written after newer."""
        ask = DocSave(text, mtime, [then] if then else [], [failed] if failed else [], force,
                      (editor, self.doc_edits.get(path)))
        if path in self.doc_busy:
            if (old := self.doc_waiting.get(path)) is not None:
                ask = dataclasses.replace(ask, thens=old.thens + ask.thens, faileds=old.faileds + ask.faileds)
            self.doc_waiting[path] = ask
            return
        self.doc_write(path, ask)

    def doc_write(self, path: str, ask: "DocSave") -> None:
        """save_doc's write, on the lane, its answer to doc_saved."""
        self.doc_busy.add(path)

        def write() -> dict:
            try:
                return self.client.write_doc(path, ask.text, ask.mtime, ask.force)
            except Exception as e:   # anything at all: said in the prompt, the edits kept
                return {"refused": str(e) or type(e).__name__}
        self.send_off(write, lambda answer: self.doc_saved(answer, path, ask))

    def doc_saved(self, answer: dict, path: str, ask: "DocSave") -> None:
        """save_doc's answer, on the UI thread: the save waiting, if any, goes next."""
        name = os.path.basename(path)

        def newest(**changes) -> "DocSave":   # the newest asked, carrying this one's thens and faileds
            later = self.doc_waiting.pop(path, None)
            if later is None:
                return dataclasses.replace(ask, **changes)
            return dataclasses.replace(later, thens=ask.thens + later.thens, faileds=ask.faileds + later.faileds,
                                       **changes)

        def ended(saved: bool = False, mtime: int | None = None) -> None:
            self.doc_busy.discard(path)
            if saved and (later := self.doc_waiting.pop(path, None)) is not None:
                self.doc_write(path, dataclasses.replace(later, mtime=mtime))   # from what this one wrote
                return
            if not saved:   # nothing written: every save waiting ends too, its edits kept
                for failed in [*ask.faileds, *(f for f in getattr(self.doc_waiting.pop(path, None), "faileds", []))]:
                    failed()

        if answer.get("conflict"):
            def chose(choice: str | None) -> None:
                if choice == "overwrite":
                    self.doc_write(path, newest(force=True))
                elif choice == "reload":
                    self.doc_waiting.pop(path, None)   # the file's text instead, as chosen
                    self.doc_busy.discard(path)
                    self.doc_written(path, answer.get("text", ""), answer.get("mtime_ns"), reloaded=True)
                else:
                    ended()
            self.push_screen(SaveConflict(f"{name} has changed on disk since you started editing. Overwrite it "
                                          "with your edits, Reload it (your edits are lost), or Cancel?"), chose)
        elif answer.get("gone"):
            self.push_screen(SaveGone(f"{name} has gone from disk since you started editing. Write it anew "
                                      "with your edits, or Cancel?"),
                             lambda choice: self.doc_write(path, newest(force=True)) if choice == "anew" else ended())
        elif "refused" in answer:
            self.push_screen(SaveFailed(f"{name} wasn't saved: {answer['refused']} (your edits are kept)"),
                             lambda _: ended())
        else:
            self.doc_written(path, ask.text, answer.get("mtime_ns"), since=ask.since)
            self.notify(f"Saved {name}")
            for then in ask.thens:
                then()
            ended(True, answer.get("mtime_ns"))

    def doc_written(self, path: str, text: str, mtime: int | None, reloaded: bool = False,
                    since: tuple | None = None) -> None:
        """A doc's file now `text` (saved, or reloaded over the edits): its kept edits dropped,
        every editor on it taking that as its base, every view of it painted again at once, and
        the panes told (a pane's doc_written: the Decisions pane asks again for the statuses).
        With since (a save landing, #391: the editor that saved, and the edits kept as it was
        asked), that editor, typed in since, keeps its buffer, unsaved, over the new base; and
        edits kept since (stashed anew, the editor closed meanwhile) stay too. Every other
        editor on it takes the text saved, as ever."""
        edit = self.doc_edits.pop(path, None)
        saver, stashed = since or (None, None)
        if since is not None and not reloaded and edit is not None and edit is not stashed and edit.text != text:
            self.doc_edits[path] = dataclasses.replace(edit, base=text, mtime=mtime, changed=False, gone="")
        for editor in [e for screen in self.screen_stack for e in screen.query(DocEditor)]:
            editor.saved(path, text, mtime, reloaded, keep=since is not None and editor is saver)
            editor.repaint()
        self.each_pane("doc_written", path)

    def leaving(self, editor: "DocEditor", path: str, back: tuple[str, str, str],
                granted: tuple[str, str] | None = None) -> None:
        """The selection moved off a doc with unsaved edits (DocEditor.follow): Save, Discard,
        or Keep editing, which goes back to it (`back`: ("item", sid, ref) for a doc item,
        ("show", path, title) for a module's doc) and opens its editor again where the cursor
        was. granted: the doc item's file and title (DocEditor.granted), gone back to by its path
        if the item has gone meanwhile."""
        if path not in self.doc_edits or editor.view.doc_path == path:   # saved or discarded meanwhile, or
            return   # the same file shown by another way (a doc item of the same path): its edits show there

        def go_back() -> None:
            nonlocal back
            if back[0] == "item" and back[1] != "file" and self.client.item(*back[1:]) is None:
                if granted is None:   # gone, and its file never granted (the daemon unreachable at open)
                    self.notify(f"{back[2]} has gone and {os.path.basename(path)} can't be opened again here: its "
                                "unsaved edits can't be saved from the wheelhouse", severity="error")
                    return
                back = ("show", *granted)   # gone with its session meanwhile (#293): its file, by its path
            if back[0] == "show":
                self.show_doc(*back[1:])
            elif back[1] != "file":   # ("item", "file", path): a module's doc of no known title stays left
                self.go_to_item(*back[1:])
            self.call_after_refresh(editor.resume, path, tuple(back[1:]) if back[0] == "show" else None)

        def answered(choice: str | None) -> None:
            edit = self.doc_edits.get(path)
            if edit is None:
                return
            if choice == "save":   # not saved after all (Cancel, refused): back to the edits, never left hidden
                self.save_doc(path, edit.text, edit.mtime, failed=go_back)
            elif choice == "discard":
                dropped(self, path)
            else:
                go_back()
        self.push_screen(LeaveEdits(f"{os.path.basename(path)} has unsaved edits."), answered)

    def paint_quote(self) -> None:
        """The answer box's title, Detail's and a full-screen doc's: the line its comment on a
        doc quotes, if any."""
        boxes = [(self.answer, self.box_target)] + [(screen.box, (screen.sid, screen.ref)) for screen in self.screen_stack
                                                     if isinstance(screen, DocView) and screen.box is not None]
        for box, target in boxes:
            quote = target and self.doc_quotes.get(target)
            title = f'> "{quote}"' if quote else None
            if getattr(box, "quoted", None) != title:   # border_title reads back as markup
                box.quoted = title
                box.border_title = Content(title) if title else None   # plain: the doc's own text

    def detail_boxes(self) -> list[Widget]:
        """#detail-more and #detail-bar, where the modules' parts of Detail go: composed once
        with the main screen, so found there once, not by a query of every widget at each
        paint (#268)."""
        if not self.detail_parts_found:
            self.detail_parts_found = list(self.main_screen.query("#detail-more, #detail-bar"))
        return self.detail_parts_found

    def paint_detail(self) -> None:
        agent, doc, shown = False, self.selected_doc(), self.shown_doc
        if (doc is not None or shown is not None) != getattr(self, "browser_offered", False):
            self.browser_offered = not getattr(self, "browser_offered", False)
            self.refresh_bindings()   # Browser in the footer while a doc shows (check_action, #436)
        self.detail.doc_key = ("file", shown[0]) if shown else None if self.viewing or not doc else self.selected
        self.detail.doc_path, gone = None, ""
        if (editor := getattr(self, "detail_editor", None)) is not None:
            editor.follow(self.detail.doc_key)
        if shown:   # a module's doc, in place of what's selected
            read = self.client.read_doc(shown[0])
            blocks, gone = file_blocks(*shown, read), (read.get("gone") or "" if read else "")
            self.detail.doc_path, self.detail.doc_mtime = os.path.realpath(shown[0]), mtime_of(read)
        elif self.viewing:
            blocks = self.conversation(self.viewing)
        elif doc:   # the file rendered, in place of a thread
            document = self.client.document(*self.selected)
            blocks, gone = doc_blocks(doc, document), (document["gone"] or "" if document else "")
            self.detail.doc_path, self.detail.doc_mtime = doc_path(doc, document), mtime_of(document)
        elif self.selected:
            blocks, agent = self.item_blocks(*self.selected)
        else:   # what was shown has gone (a followed session ended, say): not left standing
            blocks = [("note", self.detail_note or NOTHING_SELECTED)]
        if not shown and not self.viewing and self.selected and self.selected[1] and blocks and blocks[0][0] == "head" \
                and (table := getattr(self, "items_table", None)) is not None \
                and f"{self.selected[0]}|{self.selected[1]}" not in table.rows:
            blocks[0] = ("head", blocks[0][1] + " · *Hidden from the inbox*")   # picked by search, or a module (#273)
        if not shown and not self.viewing and self.selected and self.selected[1] \
                and (why := self.flag_whys.get(self.selected)):   # the coordinator's reason (#413), read with the rows
            at = 1 if blocks and blocks[0][0] == "head" else 0
            blocks = [*blocks[:at], ("note", f"_Flagged by the coordinator: {why}_"), *blocks[at:]]
        if editor is not None:
            blocks = editor.shown_in(blocks, self.detail.doc_path, gone, self.detail.doc_mtime)
        # a compaction's art over the conversation, not in it (#287, #324)
        docked = next((md for who, md in blocks if who == "dock"), None) if self.viewing and not shown else None
        blocks = [b for b in blocks if b[0] != "dock"]
        if (overlay := getattr(self, "compactor_overlay", None)) is not None:
            overlay.show(docked)
        for part in self.detail_boxes():   # a pane's parts go with an item, or a note: not a doc's
            part.display = not (shown or self.viewing or doc)
        if not agent and not isinstance(self.screen, ThreadView):   # which may follow one itself
            self.client.unfollow_agent()
        # a conversation, the session's or a subagent's, shows its newest turn, and follows it
        self.detail_follows = bool(self.viewing or agent)
        # a turn of Claude's arriving in the conversation shown, the person's own pick: the
        # tour's conversation dialog, if it's the demo's (saw). Their own words don't count
        turns = {md for who, md in blocks if who in ("claude", "tool")} if self.viewing else set()
        # while it's fetched (conversation) nothing of it is shown yet: as it lands, its turns aren't new ones
        reading = self.viewing and blocks == [("note", READING)]
        (was, before), self._shown_turns = getattr(self, "_shown_turns", (None, set())), \
            ((None, set()) if reading else (self.viewing, turns))
        if self.viewing and was == self.viewing and turns - before and self.selected == self.picked:
            self.saw(self.viewing, None, "follow")
        # an item's thread follows too once it's painted (#147): a new answer or reply shows at
        # its end. Newly selected, it shows from its top, as before
        thread = None if shown or self.viewing or doc else self.selected
        same, self._detail_thread = thread is not None and thread == getattr(self, "_detail_thread", None), thread
        text = "\n\n".join(md for _, md in blocks)
        # its items' ids clickable (#274): the session it belongs to, a module's doc none
        blocks = self.link_ids(blocks, None if shown else self.viewing or (self.selected and self.selected[0]))
        # something else shown (another doc or item, a conversation): from its top (#177)
        shows = (shown[0] if shown else None, self.viewing, None if shown or self.viewing else self.selected)
        fresh, self._detail_shows = shows != getattr(self, "_detail_shows", None), shows
        if fresh or text != getattr(self, "_detail_text", None) or blocks != getattr(self, "_detail_linked", None):
            following = ((self.detail_follows or same)
                         and self.detail_scroll.scroll_y >= self.detail_scroll.max_scroll_y - 1)
            self._detail_text, self._detail_linked = text, blocks
            self.show_detail(blocks, fresh, following)
        if hasattr(self, "detail_panes"):
            self.paint_doc_thread(doc if not shown and not self.viewing else None)

    def show_detail(self, blocks: list[tuple[str, str]], top: bool, following: bool) -> None:
        """Detail shows blocks: at once if they're rendered already, or few are new (an item's
        thread, a turn streaming in). With more than DETAIL_INLINE blocks not rendered yet (a
        conversation picked, or landing once fetched: conversation), they're shown once the selection rests for
        DETAIL_SETTLE, its blocks rendered on a thread meanwhile, the loop left to the keys: a
        burst of arrows over the inbox renders only where it stops. Each show is numbered
        (detail_gen), and one overtaken by a later show is dropped, wherever it had got to (#327)."""
        self.detail_gen += 1
        top = top or self.detail_waiting   # a show overtaken before it landed: what it was to show from the top
        if self.detail_timer is not None:
            self.detail_timer.stop()
            self.detail_timer = None
        width = self.detail.size.width
        cold = [(who, md) for who, md in blocks if who != "doc" and (who, md, width, self.console) not in _block_strips]
        if not width or len(cold) <= DETAIL_INLINE:
            self.detail_shown(self.detail_gen, blocks, top, following)
            return
        gen, console, self.detail_waiting = self.detail_gen, self.console, True

        def work() -> None:
            for who, md in cold:
                if gen != self.detail_gen:   # overtaken: what it rendered stays kept, unshown
                    return
                _block_strips(who, md, width, console)
            self.call_from_thread(self.detail_shown, gen, blocks, top, following)

        def start() -> None:
            self.detail_timer = None
            if gen == self.detail_gen:
                self.run_worker(work, thread=True, group="detail", exit_on_error=False)
        self.detail_timer = self.set_timer(DETAIL_SETTLE, start)

    def detail_shown(self, gen: int, blocks: list[tuple[str, str]], top: bool, following: bool) -> None:
        """show_detail's blocks into Detail, on the loop, unless a later show has overtaken it."""
        if gen != self.detail_gen or not self.screen_stack:
            return
        self.detail_waiting = False
        self.detail.update(render(blocks), top=top)   # a doc posted again: where it was scrolled to stays
        if following:   # stay at the newest turn or reply, unless the person has scrolled up to read
            self.call_after_refresh(self.detail_scroll.scroll_end, animate=False)

    def reached_top(self) -> None:
        """The conversation shown scrolled to its top: once it has rested there for OLDER_SETTLE
        (not just shown from the top, then sent to its end), a page more of it is asked for, from
        before what it shows, if it has more (transcript.OLDER), and not again until what it
        shows has changed: the page landed (Follower.older reads on till it shows something). Read where the conversation is read (conversation, #327); Detail keeps
        the reader's place as it lands (Transcript.update)."""
        sid = self.viewing

        def settled() -> None:
            blocks, shown = getattr(self, "_detail_linked", None) or [], (sid, getattr(self, "_detail_text", None))
            if sid != self.viewing or not self.screen_stack or self.detail_scroll.scroll_y > 0 \
                    or ("note", transcript.OLDER) not in blocks or self.older_asked == shown:   # its page not here yet
                return
            self.older_asked = shown
            self.client.older(sid)
            if not self.client.remote:   # read at the next paint, as in process it always is
                self.paint_detail()
        if sid:
            self.set_timer(OLDER_SETTLE, settled)

    def reached_end(self) -> None:
        """The conversation shown scrolled back to its end: its last page alone from now, the
        pages before it let go (#347)."""
        if self.viewing:
            self.older_asked = None
            self.client.at_end(self.viewing)

    def conversation_landed(self, sid: str) -> None:
        """A conversation fetched on a thread (conversation): shown, if it's still the one."""
        self.conversations_asked.discard(sid)
        if not self.client.has_conversation(sid):   # unreachable or busy: the tick asks again in a while
            self.conversations_tried[sid] = self.now()
            return
        self.conversations_tried.pop(sid, None)   # fetched: let go later and asked again, it's fetched at once
        if self.viewing == sid and self.screen_stack:
            self.paint_detail()

    def link_ids(self, blocks: list[tuple[str, str]], sid: str | None) -> list[tuple[str, str]]:
        """Blocks with the ids of sid's items in them clickable (search.linked, #274): its
        people's and Claude's words, its notes and a doc's text, not a heading, a tool line or
        a PR's link. With no session, as they are."""
        if not sid:
            return blocks
        refs = frozenset(it["ref"] for it in self.client.inbox(sid).items)
        return [(who, search.linked(md, sid, refs) if who in LINKED else md) for who, md in blocks]

    def paint_doc_thread(self, doc) -> None:
        """Detail's doc item: its thread, and Detail laid out for it (DocPanes)."""
        if self.detail_panes.paint(self, doc):
            self.paint_sendbar()
            self.refit()

    def doc_box(self) -> bool:
        """Whether Detail's doc item shows the answer box (DocPanes.box_shown)."""
        return self.detail_panes.box_shown(self.doc_layout)

    def doc_here(self):
        """The doc item on the screen in front, as (its DocPanes, the item, its answer box), or
        Nones: Detail's on the inbox, a full-screen doc item's (DocView)."""
        screen = self.screen
        if screen is self.screen_stack[0] and hasattr(self, "detail_panes") and self.shown_doc is None:
            doc = self.selected_doc()
            return (self.detail_panes, doc, self.answer) if doc is not None else (None, None, None)
        if isinstance(screen, DocView) and screen.sid is not None and screen.is_mounted:
            return screen.panes, self.client.item(screen.sid, screen.ref), screen.box
        return None, None, None

    def doc_in_front(self) -> tuple | None:
        """The doc on the screen in front, as the browser's server keys it (#436): ("file", path)
        for a module's (show_doc, open_doc), ("item", sid, ref) for a doc item's; else None."""
        screen = self.screen
        if isinstance(screen, DocView):
            return ("file", screen.file[0]) if screen.file else ("item", screen.sid, screen.ref)
        if screen is self.screen_stack[0] and getattr(self, "shown_doc", None):
            return ("file", self.shown_doc[0])
        if screen is self.screen_stack[0] and (doc := self.selected_doc()) is not None:
            return ("item", doc["session_id"], doc["ref"])
        return None

    def browser_doc(self, key: tuple) -> dict | None:
        """A doc published to the browser (mdserve.DocServer.read), read through the client as
        its viewer reads it: {title, path, text, stamp, warn}; None if it can't be shown."""
        if key[0] == "file":
            read = self.client.read_doc(key[1])
            if not read or read.get("refused"):
                return None
            return {"title": os.path.basename(key[1]), "path": os.path.realpath(key[1]), "text": read.get("text") or "",
                    "stamp": read.get("stamp") or read.get("gone") or "", "warn": "The file has gone." if read.get("gone") else ""}
        item, doc = self.client.item(key[1], key[2]), self.client.document(key[1], key[2])
        if item is None or doc is None:
            return None
        return {"title": f"{item['ref']} · {item['title']}", "path": doc_path(item, doc), "text": doc["text"] or "",
                "stamp": doc["stamp"] or doc["gone"] or "", "warn": "The file has gone: this is the last text read." if doc["gone"] else ""}

    def action_open_in_browser(self) -> None:
        """Alt+Shift+B: the doc in front opened in the browser (mdserve), its server started on
        first use; the page reloads itself as the file changes."""
        key = self.doc_in_front()
        if key is None:
            return
        if getattr(self, "doc_server", None) is None:
            self.doc_server = mdserve.DocServer(self.browser_read)
        url = self.doc_server.url(key)
        try:
            opened = mdserve.open_url(url)
        except OSError as e:
            opened, why = False, f" ({e})"
        else:
            why = ""
        if not opened:
            self.notify(f"Couldn't open the browser{why}: {url}", severity="warning")

    def browser_read(self, key: tuple) -> dict | None:
        """browser_doc for the doc server, asked on its thread: read as the UI's reads are
        (read_off, #391), on the command lane through the daemon, never blocking the UI thread
        on it, and waited for here up to BROWSER_READ_WAIT seconds (then TimeoutError). A timeout or the read's
        error is raised, which the server answers with a 503."""
        got, done = {}, threading.Event()

        def landed(value) -> None:
            got["doc"] = value
            done.set()
        def failed(error: Exception) -> None:   # the daemon's error: a 503, not a 404
            got["error"] = error
            done.set()
        self.call_from_thread(self.read_off, lambda: self.browser_doc(key), landed, failed)
        if not done.wait(BROWSER_READ_WAIT):
            raise TimeoutError(key)
        if "error" in got:
            raise got["error"]
        return got.get("doc")

    def repaint_doc(self) -> None:
        """The doc in front painted again: Detail's, and a full-screen one's."""
        self.paint_detail()
        if isinstance(self.screen, DocView) and self.screen.is_mounted:
            self.screen.paint()

    def pick_doc_tab(self, tab: str) -> None:
        """A doc's tab shown (tabbed): its box focused on Thread, the editor on Editor, the doc on Doc."""
        panes, doc, box = self.doc_here()
        if doc is None or self.doc_layout != TABBED:
            return
        panes.tab = tab
        self.repaint_doc()
        target = {THREAD_TAB: box, EDITOR_TAB: panes.editor, DOC_TAB: panes.viewer}[tab]
        if target.display and target.can_focus:
            self.screen.set_focus(target)

    def action_doc_tab(self, step: int) -> None:
        """Ctrl+PageUp, Ctrl+PageDown: a doc's tab before or after this one, round."""
        panes, doc, _ = self.doc_here()
        if doc is None or self.doc_layout != TABBED:
            return
        tabs = panes.tab_names()
        self.pick_doc_tab(tabs[(tabs.index(panes.tab) + step) % len(tabs)] if panes.tab in tabs else DOC_TAB)

    def action_doc_layout(self) -> None:
        """Ctrl+L while a doc item shows: split and tabbed swapped, and kept (DOC_LAYOUT), for
        Detail and full screen alike."""
        panes, doc, box = self.doc_here()
        if doc is None:
            return
        self.doc_layout = SPLIT if self.doc_layout == TABBED else TABBED
        self.client.set_setting(DOC_LAYOUT, self.doc_layout)
        if self.doc_layout == TABBED:   # the tab for what had focus
            panes.tab = EDITOR_TAB if panes.editor.has_focus else THREAD_TAB if box.has_focus else DOC_TAB
        self.repaint_doc()
        self.notify(f"docs: {self.doc_layout}")

    def type_to_thread(self, event: events.Key) -> bool:
        """A key typed on a doc's Doc tab (tabbed), the doc focused: the Thread tab shown, with
        it typed into the box, so a comment is a keystroke away. Whether it took the key."""
        if not (event.is_printable and event.character) or self.doc_layout != TABBED:
            return False
        panes, doc, box = self.doc_here()
        if doc is None or panes.tab != DOC_TAB or self.focused is not panes.viewer:
            return False
        self.pick_doc_tab(THREAD_TAB)
        self.screen.set_focus(box)
        box.insert(event.character)
        return True

    def conversation(self, sid: str) -> list[tuple[str, str]]:
        """A session's conversation. One the daemon has yet to send is fetched on a thread,
        "reading …" shown meanwhile, and Detail painted again once it's here, if it's still
        the one shown: the loop never waits on the daemon for it (#327)."""
        if self.client.remote and not self.client.has_conversation(sid):
            tried = self.conversations_tried.get(sid)
            if sid not in self.conversations_asked and (tried is None or self.now() - tried >= CONVERSATION_RETRY):
                self.conversations_asked.add(sid)

                def work() -> None:
                    try:
                        self.client.conversation(sid)
                    finally:   # fetched, refused or failed: the landing is said, and asked again no sooner than CONVERSATION_RETRY
                        self.post(functools.partial(self.conversation_landed, sid))
                self.spawn(work, "conversation")
            return [("note", READING)]
        blocks = self.client.conversation(sid)
        if blocks is None:   # the session went
            self.selected = None
            return [("note", "_gone_")]
        return blocks

    # the modules' panes (api.py)

    async def mount_panes(self) -> None:
        """The modules' panes, mounted once the app's own widgets are, so a module whose id
        one of them has gets a card rather than shadowing it."""
        taken = {w.id for w in self.screen.query("*") if w.id}
        for place in self.query(".slot"):
            await place.mount_all(list(self.hosted(place.name, taken)))
        await self.mount_detail_parts()
        self.place_panes(kept_slots(self.client.setting(SLOTS_KEY)))
        self.collapse()
        self.fit_panes()

    async def mount_detail_parts(self) -> None:
        """Each pane's parts of the Detail pane (api, `detail_parts`): a "body" scrolling under
        the thread, a "bar" under that. The pane shows and hides them; Detail hides them all
        while it shows a doc or a conversation (paint_detail). One that raises gets a toast."""
        for widget in list(self.panes):
            if not callable(parts := getattr(widget, "detail_parts", None)):
                continue
            try:
                got = parts() or {}
                for where in ("body", "bar"):
                    if (part := got.get(where)) is not None:
                        await self.query_one("#detail-more" if where == "body" else "#detail-bar").mount(part)
            except Exception as e:
                self.notify(f"{widget.id}: its Detail parts: {type(e).__name__}: {e}", severity="error")

    # the panes' places (.plan/modules.md, "Swapping panes", D116)

    def slots(self) -> dict[str, Slot]:
        """The seven slots, by name, on the inbox's screen whichever screen is on top."""
        return {s.name: s for s in self.screen_stack[0].query(Slot)}

    def default_slots(self) -> dict[str, str]:
        """Each pane's default slot, {pane: slot}: the core's, then the modules' as they
        declare them (api.Pane.slot), never where they are now."""
        return {**{pane: home for pane, (_, home) in CORE_PANES.items()}, **self.pane_homes}

    def layout_now(self) -> dict[str, str]:
        """Where each pane is, {slot: pane}, an empty slot left out."""
        return {name: pane_of(place.children[0]) for name, place in self.slots().items() if place.children}

    def place_panes(self, saved: dict[str, str]) -> None:
        """Every pane moved to where arrange puts it, from the layout kept (`saved`), each
        slot's widgets together, a card with its module's pane."""
        slots = self.slots()
        where = arrange(saved, self.default_slots())
        moving = [(w, slots[where[pane_of(w)]]) for place in slots.values() for w in list(place.children)
                  if where.get(pane_of(w), place.name) != place.name]
        for widget, to in moving:
            rehome(widget, to)

    def collapse(self) -> None:
        """An empty slot collapses, and the splitter between it and its neighbour with it:
        its column's other slots share the room. A column with every slot empty collapses too,
        and the last column shown takes the rest of the width (1fr, as Detail's does), each
        column splitter before it sizing its column against that one."""
        screen = self.screen_stack[0]
        for place in screen.query(".slot"):
            place.display = bool(place.children)
        columns = list(screen.query(".column"))
        for column in columns:
            column.display = any(place.display for place in column.query(".slot"))
        shown = [c for c in columns if c.display]
        last = shown[-1] if shown else None
        sizing = {"#" + c.id: c for c in columns}
        for splitter in screen.query(Splitter):
            if (column := sizing.get(splitter.sized_selector)) is not None:
                splitter.display = column.display and column is not last
                if last is not None:
                    splitter.flex_selector = "#" + last.id
                if column is last:
                    column.styles.width = "1fr"
                    column.filling = True
                elif getattr(column, "filling", False):   # the rest no more: its own width again
                    column.filling = False
                    splitter.apply(splitter.fraction)
        self.lay_columns()

    def fit_panes(self) -> None:
        """Each slot and column at least as big as its panes need (PANE_MINIMUM), wherever
        they are: a wide pane swapped into a narrow slot grows it, and fit shrinks the rest."""
        columns: dict[Widget, int] = {}
        for place in self.slots().values():
            need = [minimum(w) for w in place.children]
            rows = max((h for _, h in need), default=0)
            place.styles.min_height = rows if rows > cells(place.styles.base.min_height) else None
            column = place.parent if place.parent.has_class("column") else place
            columns[column] = max([columns.get(column, 0)] + [w for w, _ in need])
        for column, cols in columns.items():
            column.styles.min_width = cols if cols > cells(column.styles.base.min_width) else None

    def slot_at(self, at: Offset) -> Slot | None:
        """The slot under a screen point, on the inbox's screen; None outside them."""
        screen = self.screen_stack[0]
        if self.screen is not screen:
            return None
        try:
            widget, _ = screen.get_widget_at(at.x, at.y)
        except NoWidget:   # off the screen
            return None
        return next((w for w in widget.ancestors_with_self if isinstance(w, Slot)), None)

    class LayoutChanged(Message):
        """Panes moved between slots (a swap, or Reset layout), for whatever needs to know.
        Nothing listens yet: the tour's callout follows its pane on the screen's layout
        refresh (screen_layout_refresh_signal), which a swap causes too."""

    def swap(self, one: Slot, other: Slot) -> None:
        """A pane dragged by its title onto another (Slot): the two swap slots, each keeping
        its widgets and their state, and the layout is kept for next time. A slot kept for
        an absent module's pane stays kept for it."""
        mine, theirs = list(one.children), list(other.children)
        for widget in mine:
            rehome(widget, other)
        for widget in theirs:
            rehome(widget, one)
        now = self.layout_now()
        present = set(self.default_slots())
        held = {s: p for s, p in kept_slots(self.client.setting(SLOTS_KEY)).items()
                if s in api.SLOTS and s not in now and p not in present}
        self.client.set_setting(SLOTS_KEY, json.dumps({**now, **held}, sort_keys=True))
        self.relaid()

    def relaid(self) -> None:
        self.collapse()
        self.fit_panes()
        self.fit_compact()
        self.post_message(self.LayoutChanged())

    def fit_compact(self) -> None:
        """A slot whose panes are all compact (a module pane with nothing to show sets
        `compact`, api) keeps only their least rows (PANE_MINIMUM), and the other slot in its
        column's other slots share the room it gives up (columns.py, lay_columns). Only in a
        column showing two slots or more, not all of them compact: alone in its column, it
        keeps its normal size. A pane calls it through
        Context.relayout when its `compact` changes."""
        screen = self.screen_stack[0]

        def idle(place: Widget) -> bool:
            shown = [w for w in place.children if w.display]
            return bool(shown) and all(getattr(w, "compact", False) for w in shown)

        for place in screen.query(".slot"):
            column = place.parent
            pair = [s for s in column.query(".slot") if s.display] if column.has_class("column") else [place]
            compact = len(pair) >= 2 and idle(place) and not all(idle(s) for s in pair)
            place.set_class(compact, "-compact")
            place.styles.height = max(minimum(w)[1] for w in place.children if w.display) if compact else None
        for splitter in screen.query(Splitter):
            if not isinstance(splitter, SlotSplitter) and (panes := splitter.panes()) and all(
                    p.has_class("slot") for p in panes):
                splitter.apply(splitter.fraction)
        self.lay_columns()
        self.refit()

    # a column's slots (columns.py, #111): one rule for any column

    def lay_columns(self) -> None:
        """Each column of slots laid out by columns.lay: an empty slot hidden, a compact one at
        its own rows, and the rest sharing what's left by their weights. Each splitter joined to
        the two weighted slots it moves rows between, or hidden. In a column too short for their
        least rows a slot's min-height goes down to the rows it gets (columns.squeezed)."""
        if not self.screen_stack:
            return
        for column in self.screen_stack[0].query(".column"):
            splitters = [w for w in column.children if isinstance(w, SlotSplitter)]
            if not splitters:
                continue
            slots, places = self.column_slots(column)
            weighted = {s.name for s in slots if s.own is None}
            for splitter, pair in zip(splitters, columns.pairs([s.name for s in slots], weighted)):   # each before its slot
                splitter.pair = (places[pair[1]], places[pair[0]]) if pair else None
                splitter.display = pair is not None
            if weighted and columns.room(column.size.height, slots) > 0:
                least_ = {s.name: s.least for s in slots}
                for name, n in columns.lay(column.size.height, slots, self.weights).items():
                    if name in weighted:
                        places[name].styles.height = n
                        places[name].styles.min_height = min(n, least_[name])

    def column_slots(self, column: Widget) -> tuple[list[columns.Slot], dict[str, Widget]]:
        """A column's slots as columns.py sees them (hidden: no rows of its own; compact: its
        panes' least), and each slot's widget by name."""
        places = {s.name: s for s in column.query(".slot")}
        slots = [columns.Slot(name, least(place), None if place.display and not place.has_class("-compact")
                              else compact_rows(place) if place.display else 0)
                 for name, place in places.items()]
        return slots, places

    def drag_column(self, column_id: str, above: str, below: str, delta: int, kept: dict[str, float]) -> None:
        """A splitter dragged `delta` rows from where it began, the weights then `kept`: those
        two slots' weights set (columns.dragged), so the line follows the pointer."""
        column = self.screen_stack[0].query_one(f"#{column_id}")
        slots, _ = self.column_slots(column)
        self.weights = columns.dragged(column.size.height, slots, kept, above, below, delta)
        self.lay_columns()

    @on(SlotSplitter.Weighed)
    def keep_weights(self, event: SlotSplitter.Weighed) -> None:
        """A column's weights kept for next time; a double-click: its defaults back."""
        if event.reset:
            column = self.screen_stack[0].query_one(f"#{event.splitter.column}")
            gone = {s.name for s in column.query(".slot")}
            self.weights = {k: v for k, v in self.weights.items() if k not in gone}
            self.lay_columns()
        self.client.set_setting(LAYOUT + columns.WEIGHTS_KEY, json.dumps(self.weights) if self.weights else None)

    def action_open_url(self, url: str) -> None:
        """A click on a PR's link (prs.link): the whole URL in the browser."""
        self.open_url(url)

    def open_url(self, url: str, *, new_tab: bool = True) -> None:
        """A web page in the browser, and nothing else: no file:, no other scheme (#139)."""
        if url.startswith(("https://", "http://")):
            super().open_url(url, new_tab=new_tab)

    def notify(self, message: str, *, markup: bool = False, **kwargs) -> None:
        """A toast, plain unless asked: its message often holds a session's text, which as
        markup could hold an [@click=...] (#139)."""
        super().notify(message, markup=markup, **kwargs)

    def action_reset_layout(self) -> None:
        """Reset layout, in the command palette: every pane in its default slot and every
        splitter at the stylesheet's size, with nothing kept for either."""
        self.client.set_setting(SLOTS_KEY, None)
        self.place_panes({})
        for splitter in self.screen_stack[0].query(Splitter):   # the weights below hold a SlotSplitter's
            if not isinstance(splitter, SlotSplitter):
                splitter.apply(None)
                self.client.set_setting(LAYOUT + splitter.key, None)
        self.weights = {}
        self.client.set_setting(LAYOUT + columns.WEIGHTS_KEY, None)
        self.relaid()
        self.notify("Layout reset: every pane in its default place.")

    def get_system_commands(self, screen: Screen):
        yield from super().get_system_commands(screen)
        yield SystemCommand("Ask the wheelhouse", "A chat that answers how-to questions about the wheelhouse, "
                            "from its help and its source (Alt+Q)", self.action_helper)
        yield SystemCommand("Reset layout", "Put every pane back in its default place, and the dividers at their default sizes",
                            self.action_reset_layout)
        yield SystemCommand("Session steps", "What the wheelhouse tells a session when it compacts, ends, resumes or "
                            "its PR merges, and the handoff it keeps", self.action_session_steps)

    def action_session_steps(self) -> None:
        """Session steps, from the command palette: its table read off the UI thread while the
        dialog's place shows (open_after_read), and each switch changed kept, on the lane (#391)."""
        def chosen(changed: dict | None) -> None:
            for (event, switch), on in (changed or {}).items():
                self.send_off(functools.partial(self.client.set_step, event, switch, on))
            if changed is not None and not self.steps_chosen:   # answered: the first-press dialog has nothing left to offer
                self.send_off(lambda: self.client.choose_steps({}), lambda _: setattr(self, "steps_chosen", True))
        self.open_after_read("SESSION STEPS", self.client.steps_table, SessionSteps, chosen)

    def first_press(self, button: str, then: Callable[[], None], target: object = None) -> None:
        """A press of anything that fires a step with add-ons (button, its id), acted on by
        then, which carries what it acts on, taken as it was pressed (#391 review: a selection
        moved meanwhile never redirects it). Before the first such press, the first-press
        dialog (FirstSteps): its answer kept, then the press acted on; Esc cancels it. Whether
        the steps are chosen is read off the UI thread (read_off, #391): a press meanwhile waits
        with it, one per button and target (the same press again stands once), and none is
        dropped. In process, read at once."""
        if self.steps_chosen:
            then()
            return
        self.steps_waiting[(button, target)] = then
        if self.steps_reading:   # the read under way acts on it too
            return
        self.steps_reading = True

        def asked(table) -> None:
            self.steps_reading = False
            if not isinstance(table, Exception) and not table.get("chosen"):
                self.push_screen(FirstSteps(self.client.sdk), answered)
                return
            if not isinstance(table, Exception):
                self.steps_chosen = True
            self.steps_go()   # chosen, or a daemon on older code or unreachable: as before

        def answered(ticks: dict | None) -> None:
            if ticks is None:   # Esc: the presses waiting are cancelled
                self.steps_waiting.clear()
                return

            def chosen(_) -> None:
                self.steps_chosen = True
                self.steps_go()
            self.send_off(lambda: self.client.choose_steps(ticks), chosen, failed=self.steps_waiting.clear)
        self.read_off(self.client.steps_table, asked, asked)

    def steps_go(self) -> None:
        """The presses first_press held, acted on, in the order pressed."""
        waiting, self.steps_waiting = self.steps_waiting, {}
        for then in waiting.values():
            then()

    def hosted(self, slot: str, taken: set[str]):
        """The widgets for a slot: each module's pane, or a card saying why it isn't running
        (it didn't load, its factory raised or made no widget, or its id is taken by another
        module or by the app's own widgets, `taken`)."""
        for item, pane in api.panes(self.modules, slot):
            try:
                if pane is None:
                    raise RuntimeError(item.error)
                if (other := self.module_ids.get(item.module.id)) is not None:
                    raise RuntimeError(f"its id {item.module.id!r} is taken by {other}")
                if item.module.id in taken:
                    raise RuntimeError(f"its id {item.module.id!r} is taken by the wheelhouse")
                widget = pane.surfaces["tui"](self.module_ctx(item.module.id))
                if not isinstance(widget, Widget):
                    raise TypeError(f"its tui surface made a {type(widget).__name__}, not a widget")
                widget.id = item.module.id
                self.module_ids[item.module.id] = item.name
                self.panes.append(widget)
            except Exception as e:
                widget = Static(Text(f"{item.name}: {e}", style="dim"), classes="module-error")
                widget.pane_id = item.name   # in a layout, the card stands for its module's pane
            self.pane_homes.setdefault(pane_of(widget), slot)   # its declared slot (api.Pane.slot), for good
            yield widget

    def each_pane(self, hook: str, *args) -> None:
        """Calls a hook on every pane that has it. One that raises is swapped for a card
        saying so; the app and the other panes carry on. Textual's own Widget.animate is
        not the hook: a pane without one isn't called."""
        for widget in list(self.panes):
            if widget.parent is None:   # not mounted yet (mount_panes) or gone: no hook, and no card to put in its place
                continue
            try:
                if getattr(type(widget), hook, None) not in (None, getattr(Widget, hook, None)):
                    began = time.perf_counter()
                    getattr(widget, hook)(*args)
                    self.pane_timed(widget, hook, time.perf_counter() - began)
            except Exception as e:
                self.panes.remove(widget)
                card = Static(Text(f"{widget.id}: {type(e).__name__}: {e}", style="dim"), classes="module-error")
                card.pane_id = widget.id
                widget.parent.mount(card, after=widget)
                widget.remove()

    def pane_timed(self, widget: Widget, hook: str, took: float) -> None:
        """A module pane's hook took `took` seconds (each_pane, #401): over PANE_SLOW, a line in
        app.log beside the database, once a PANE_SLOW_EVERY for each pane and hook, so a slow
        pane is named without filling the log."""
        key, at = (str(widget.id), hook), time.monotonic()
        if took < PANE_SLOW or at - self.pane_slow_said.get(key, -PANE_SLOW_EVERY) < PANE_SLOW_EVERY:
            return
        self.pane_slow_said[key] = at
        line = f"{away.stamp(away.now())} slow pane: {key[0]} {hook} took {took * 1000:.0f} ms\n"
        with contextlib.suppress(OSError):
            with open(self.ctx.state_dir / "app.log", "a") as log:
                log.write(line)

    def focus_sid(self) -> str | None:
        """The session in context, for the modules: followed (the current session, D20), else
        the highlighted item's. With neither, None: the stats pane shows every running session."""
        sid = self.filter_sid or (self.selected[0] if self.selected else None)
        return sid if any(s["id"] == sid for s in self.sessions) else None

    def stats_sid(self) -> str | None:
        """The session the stats pane shows: the selected one alone. With none selected, not
        the highlighted item's (focus_sid), whose context would read as every session's: the
        pane shows all sessions' totals then."""
        return self.filter_sid if any(s["id"] == self.filter_sid for s in self.sessions) else None

    def module_sessions(self) -> list[dict]:
        dead = self.lifeless_sids()
        return [{"id": s["id"], "name": s["name"] or short(s["id"]), "running": self.running(s["id"]),
                 "dead": s["id"] in dead, "context": host_context(s), "cwd": s["cwd"], "doc_dirs": docroots.declared(s["doc_dirs"]),
                 **self.client.model_state(s),
                 **({"effort": self.efforts[s["id"]][-1]} if self.efforts.get(s["id"]) else {})} for s in self.sessions]

    def set_effort(self, sid: str, effort: str) -> None:
        """The stats pane's slider moved: shown at once (efforts, laid over the session's
        model_state), so the next key of a burst moves on from there, and written on the lane
        (send_off, #391). Said only if it didn't take, and the slider back as the daemon has it."""
        asked = self.efforts.setdefault(sid, [])
        asked.append(effort)
        self.each_pane("landed", sid)   # a repaint, not a tick

        def settled() -> None:   # the daemon's word, fetched with it, from now on
            asked.remove(effort)
            if not asked:
                self.efforts.pop(sid, None)
            self.each_pane("landed", sid)

        def call() -> Done:   # one that took says nothing; one refused says why (sent_landed)
            done = self.client.set_effort(sid, effort)
            if done.ok:
                done.notices = []
            return done
        self.send_off(call, settled=settled, shown=True)

    def lifecycle_buttons(self, s) -> list[tuple[str, str, bool, bool]]:
        """A session's lifecycle buttons (LIFECYCLE), as show_button takes them, each shown
        only where it applies (#62, D26), captioned for its state (hub.VERBS): Rename on a
        running (Active) session; Relaunch on any, captioned Unpark on a Parked one; Park on
        any that isn't Parked; Forget on any, captioned Stop & Forget on an Active one; Fork
        on any; and Model on one running in a wheelhouse host (Q52: never a tab's) while SDK mode is on:
        out of it, a host's session runs on as it was set (features.py)."""
        if s is None:   # none selected: shown, disabled, but Model, which few sessions have
            return [(id_, caption, True, id_ != "model") for caption, id_ in LIFECYCLE]
        state = self.state(s)
        hosted = state == "active" and runner(s) == "sdk" and not s["shell"]
        caption = {verb: VERBS.get((state, verb), ("", False))[0] for verb in ("relaunch", "park", "end")}
        busy = self.busy_buttons(s)
        return [("rename", "Rename", False, state == "active"),
                ("relaunch", caption["relaunch"], busied("relaunch" in busy), True),
                ("park", "Park", busied("park" in busy), state != "parked"),
                ("end", caption["end"], busied("end" in busy), True),
                ("model", "Model", busied("model" in busy), hosted and self.client.sdk),
                ("fork", "Fork", busied("fork" in busy), True)]

    def state(self, s) -> str:
        """A session's state (hub.VERBS): active, available or parked."""
        return hub_state(self.statuses.get(s["id"], "dead"), s["parked"])

    def controls(self, s) -> list[tuple[str, str, bool, bool]]:
        """A session's conversation buttons (CONVERSATION), as show_button takes them: (id,
        caption, disabled, shown). s: the session's row, or None with no session: then Mode
        and Send show, disabled, and the rest don't. Mode applies to any session, its queue
        kept for it while it's dead; Send only to one that isn't dead, which can't receive
        (D30); Interrupt and Compact only to one running in a wheelhouse host (#62); Shell to any,
        and with none (#257)."""
        if s is None:   # Shell opens at home (#257)
            return [(id_, label, id_ != "shell", id_ in ("mode", "send", "shell")) for label, id_, _ in CONVERSATION]
        if self.sends_now(s["id"]):   # its old monitor would deliver a draft at once anyway
            mode_ = ("Can't queue: relaunch", True)
        else:
            mode_ = (f"Mode: {mode(s).capitalize()}", False)
        n = s["drafts"]
        hosted = runner(s) == "sdk" and self.running(s["id"]) and not s["shell"]
        dead = self.statuses.get(s["id"]) == "dead"
        busy = self.busy_buttons(s)
        return [("mode", *mode_, True), ("send", f"Send ({n})", not n, not dead),
                # Interrupt also while a host's session is blue but not running (a Relaunch stopping it,
                # its launch starting): it aborts the operation (#249). Shell (#257) is no operation: always on
                *[(b, b.capitalize(), busied(b in busy), hosted or b == "interrupt" and runner(s) == "sdk" and bool(operating(s)))
                  for b in ("interrupt", "compact")], ("shell", "Shell", False, True)]

    def busy_buttons(self, s) -> set[str]:
        """A session's busy buttons (#107): those whose action, pressed here or shown under way
        in its row (under_way), hasn't landed, for at most BUSY_FOR (follow_presses). Compact on
        the question suggesting it, with Compact's own: the same command."""
        busy = {b for (sid, b), press in self.pressed.items() if sid == s["id"] and not press.expired}
        if s["id"] in self.compacting():   # under way, however it was asked for (#150)
            busy |= {"compact"}
        return busy | {"compact-now"} if "compact" in busy else busy

    def focus_compactions(self) -> None:
        """A compaction cycle that has started since the last refresh, whoever asked (Compact
        here, the session's request_compact, a /compact in its tab): its conversation shown
        (follow) and the inbox focused on its row, so its overlay and stage lines are in view (#324).
        Not on the app's first refresh with the sessions loaded (a cycle already under way isn't news), never focus
        taken from a text box with something typed in it (the row selected all the same, but for
        the answer box: selecting would swap its text under the person, retarget), nor from a
        dialog or full screen in front. Nor at all while Detail's doc editor has the focus or
        unsaved edits (editing_doc). Several at once: the last listed."""
        if not self.client.sessions_loaded():
            return   # the daemon's list not fetched yet (unreachable, busy): no baseline from nothing
        cycles = {(s["id"], s["compaction_id"]) for s in self.sessions
                  if compacting_now(s) and self.running(s["id"])}
        started, self.cycles_seen = (cycles - self.cycles_seen if self.cycles_seen is not None else set()), cycles
        if not started:
            return
        sid = next(s["id"] for s in reversed(self.sessions) if s["id"] in {sid for sid, _ in started})
        main = self.screen is self.main_screen
        typing = isinstance(self.focused, (TextArea, Input)) and bool(self.focused.text if isinstance(self.focused, TextArea)
                                                                       else self.focused.value)
        if typing and self.focused is self.answer or self.editing_doc():
            return
        if self.filter_sid != sid or self.selected != (sid, None):
            self.follow(sid)
        if main and not typing:
            self.items_table.focus()

    def editing_doc(self) -> bool:
        """Detail's doc editor open with the focus or unsaved edits: a selection the app moves on
        its own (a compaction starting, a session just launched) would close it under the person,
        and with edits put Save, the Enter default, under their next keystroke (#282)."""
        editor = getattr(self, "detail_editor", None)
        return editor is not None and editor.key is not None and (editor.edited or editor.has_focus)

    def hold_doc_edited(self, key: str) -> bool:
        """The selected doc item's row gone from the inbox while Detail's editor is on it
        (editing_doc), not by the person's Delete (#293): the editor stays open and nothing is
        asked, as for a selection the app would move (#282). Its session parked, say: the item
        stays selected, shown hidden from the inbox (peeked, #273). Gone with its session (ended),
        with unsaved edits: the editor goes on with the file by its path (show_doc), which it
        may still save (DocEditor.granted). True if held."""
        editor = getattr(self, "detail_editor", None)
        if editor is None or self.shown_doc or not self.editing_doc() or editor.key != tuple(key.split("|")):
            return False
        if self.client.item(*editor.key) is not None:
            self.peeked = key
            self.items_table.show_cursor = False
            return True
        if not editor.edited or editor.granted is None:
            return False
        path, title = editor.granted
        editor.key, editor.came = ("file", path), (path, title)   # the viewer's key for it, below: no leaving
        self.selected = None   # first: a selection set gives way to no module's doc
        self.shown_doc = (path, title)
        self.items_table.show_cursor = False
        self.notify(f"{key.split('|')[1]} has gone: {os.path.basename(path)} stays open "
                    "with your edits, and Ctrl+S saves it", severity="warning")
        return True

    def compacting(self) -> set[str]:
        """The running sessions being compacted (hub.compacting_now, from the store): their
        conversation rows dim and Compact is off. A stopped host's cycle counts for neither, though
        its eye stays blue (blue) until the hub's sweep ends it (#165, #249)."""
        return {s["id"] for s in self.sessions if compacting_now(s) and self.running(s["id"])}

    def blue(self) -> set[str]:
        """The sessions in an operation (hub.operating, #249): their eye is blue, running or not."""
        return {s["id"] for s in self.sessions if operating(s)}

    def press(self, sid: str, button: str, ref: str | None = None) -> None:
        """A busy button's action sent: the button off from now (busy_buttons)."""
        self.pressed[(sid, button)] = Press(Press.now(), stamp(), ref=ref)

    def follow_presses(self) -> None:
        """Each refresh, the busy buttons against the store: an action shown under way is
        seen, and one seen and no longer under way has landed, as has an Interrupt the host
        has stamped since, the question's Compact once the question closes, and anything
        once its session goes, or, but for OUTLIVE's, stops running. One with no word in
        BUSY_FOR comes back on, said if it was pressed here. One under way that wasn't pressed
        here (another app's, or before this one started) is followed as if it had been."""
        now = Press.now()
        rows = {s["id"]: s for s in self.sessions}
        for sid, times in list(self.forking.items()):   # a fork with no word in BUSY_FOR: let go
            if not (kept := [at for at in times if now - at < BUSY_FOR]):
                del self.forking[sid]
                self.fork_from.pop(sid, None)
            else:
                self.forking[sid] = kept
        for s in self.sessions:
            for button in BUSY_BUTTONS:
                if (s["id"], button) not in self.pressed and self.under_way(button, s):
                    self.pressed[(s["id"], button)] = Press(now - asked_ago(s, button), stamp(), pressed=False)
        for (sid, button), press in list(self.pressed.items()):
            s = rows.get(sid)
            if s is None or button not in OUTLIVE and self.statuses.get(sid) not in ("live", "stalled"):
                del self.pressed[(sid, button)]
                continue
            on = self.under_way(button, s)
            press.seen |= on
            landed = (press.seen and not on
                      or button == "interrupt" and (models.field(s, "interrupted_at") or "") >= press.at
                      or button == "compact-now" and self.client.compact_question((sid, press.ref)) is None)
            if landed:
                del self.pressed[(sid, button)]
            elif not press.expired and now - press.since >= BUSY_FOR:
                press.expired = True
                if press.pressed:
                    self.notify(f"no word from {self.display_name(s)} after {BUSY_FOR} s", severity="warning")
                if not on:   # nothing in the store to wait on: gone, so a later one is followed afresh
                    del self.pressed[(sid, button)]

    def under_way(self, button: str, s) -> bool:
        return under_way(button, s, self.statuses.get(s["id"], "dead"), s["id"] in self.relaunching)

    def bar_widgets(self, screen: Screen) -> tuple:
        """A screen's send bar, answer hints, permission buttons, Compact question buttons, answer
        boxes, Deny reasons and Run rows: held once its bar is there, as they're composed with it
        and live as long as the screen."""
        held = self.held_bars.get(screen)
        if held is None:
            held = (next(iter(screen.query(SendBar)), None), list(screen.query(Hint)), list(screen.query(PermissionButtons)),
                    list(screen.query(CompactButtons)), list(screen.query(Compose)), list(screen.query(DenyReason)),
                    list(screen.query(RunButtons)))
            if held[0] is not None:
                self.held_bars[screen] = held
        return held

    def paint_sendbar(self) -> None:
        """The bar on the screen in front: Send all, and the hint, permission buttons (with no
        answer box: a permission is answered by its buttons alone), Compact question buttons
        and activity of the session in context there; a full-screen item's bar also has its
        session's conversation buttons."""
        bar, hints, permission_rows, compact_rows, boxes, reasons, run_rows = self.bar_widgets(self.screen)
        if bar is None:
            return
        item = self.bar_item(self.screen)   # first: it settles. Asked once, not at each use (#268)
        asking = self.asking(item) is not None
        for r in reasons:   # Deny's reason, for the item in context while it still asks
            if r.target is not None and not (asking and r.target == item):
                r.target = None
        denying = any(r.target for r in reasons)
        waiting = self.notes_waiting(item)
        nudged = waiting or self.nudged(item)
        for row in compact_rows:
            row.waiting(waiting)
        sessions = {s["id"]: s for s in self.sessions}
        s = sessions.get(self.bar_session(self.screen))
        if bar.conversation:
            for args in self.controls(s):
                show_button(bar, *args)
        total = sum(x["drafts"] for x in self.sessions if not self.dead(x["id"]))   # Send all skips the dead
        sends = "send" if s is not None and (mode(s) == "immediate" or self.sends_now(s["id"])) else "queue"
        for h in hints:
            h.set_base(DENY_HINT if denying else PERMISSION_HINT if asking else COMPACT_HINT if nudged
                       else hint(sends))
        thread = boxed(self.screen)   # a full-screen item's own box: a ThreadView's, a doc item's DocView's
        if isinstance(self.screen, DocView):
            doc = reading = self.screen.panes is not None and not self.screen.panes.box_shown(self.doc_layout)
        else:
            doc = not thread and (self.shown_doc is not None or self.selected_doc() is not None)
            # a module's doc: no box; a doc item's, its thread's box, but for its Doc and Editor
            # tabs and the editor open in split (doc_box)
            reading = doc and (self.shown_doc is not None or not self.doc_box())
        doc_gone = not thread and not doc and self.detail.has_focus   # the box back in its place: focus with it
        if not thread:   # the doc a Tab stop (TAB_ORDER)
            self.detail.can_focus = doc
        splitters = [] if thread else [self.answer_splitter]
        for rows, shown in ((permission_rows, asking and not denying), (reasons, denying), (compact_rows, nudged),
                            (boxes, not asking and not reading), (hints, not reading), (splitters, not reading)):
            for row in rows:
                if row.display != shown:
                    if not shown and row.has_focus_within:   # the box goes: its keys with it
                        self.screen.set_focus(None if thread else self.items_table)
                    row.display = shown
                    if shown and thread and isinstance(row, Compose):
                        self.screen.set_focus(row)   # the thread's box back: its place to type
                    self.refit()   # a row more or less over the answer box
        if doc_gone and not self.focus_answer():
            self.screen.set_focus(self.items_table)
        command = self.command_item(item, also=("running",))   # shown while running, disabled (#339)
        for row in run_rows:
            if row.display != (command is not None):
                row.display = command is not None
                self.refit()
            if command is not None:
                show_button(row, "run-command", "Run", command["status"] == "running")
        compacting = s is not None and "compact-now" in self.busy_buttons(s)
        for row in compact_rows:
            show_button(row, "compact-now", "Compact", busied(compacting), not waiting)
        show_button(bar, "send-all", f"Send all ({total})", not total)
        if s is not None and runner(s) == "sdk":
            bar.activity("in a shell tab" if s["shell"] else (s["activity"] or "") if self.running(s["id"]) else "")
        else:
            bar.activity("")

    def saw(self, sid: str, ref: str | None, step: str | None = None) -> None:
        """The person opened something of the demo's: a question, or watched a turn arrive in
        its conversation (step "follow", from paint_detail). Called only from what the person
        does, never from automatic selection: Enter at once, their own selection once they
        have looked at it (dwelt), their own pick of the conversation."""
        tour = self.tour
        if tour is None or tour.sid != sid:
            return
        if step is None and ref is None:   # its conversation picked
            step = "talk"
        elif step is None:
            item = self.client.item(sid, ref)
            step = {"question": "open", "doc": "read", "decision": "decision"}.get(item and item["kind"])
        facts = self.client.tutorial()
        if step == "follow" and not (facts and facts["replied"]):   # a turn before the reply is its own first run
            return
        if step and step not in tour.seen:   # once is enough
            tour.seen.add(step)
            self.show_tour()

    def begin_tour(self) -> None:
        self.tour = Tour(self.client.sdk)
        self.show_tour()

    def begin_topup(self, at: str | None = None) -> None:
        """An upgrader's top-up (tour.TOPUP): the pending tips shown now, at `at` if it was
        paused there, then every release's notes since the last ones seen. No demo, no tokens."""
        _, found = self.tour_offer(stored=True)
        self.tour = Tour(self.client.sdk, pending=found, notes_seen=self.client.tour_state().get("notes_seen"))
        if at:
            self.tour.resume(at)
        self.tour_showing = None
        self.show_tour()

    def tour_offer(self, stored: bool = False) -> tuple[str | None, list]:
        """What the tour has to offer now (tour.opening): nothing while one is under way, else
        what's stored (a tour the app quit in the middle of, too). stored: what the store says, whatever
        runs (begin_topup's pending features)."""
        if not stored and self.tour is not None:
            return None, []
        st = self.client.tour_state()
        if "seen" not in st:   # not known (a daemon that doesn't say): nothing to offer, not everything
            return None, []
        main = self.screen_stack[0] if self.screen_stack else None
        # kept while the tour's state, the mode and the screen are as they were (#327): a pane's
        # search (callout.find) for every unseen feature cost 20 ms a tick. A pane mounted or
        # moved since shows within TOUR_OFFER_KEPT seconds
        key = (stored, repr(st), self.client.sdk, id(main), main and main.size, int(self.now() // TOUR_OFFER_KEPT))
        if self.tour_offered is not None and self.tour_offered[0] == key:
            return self.tour_offered[1]
        pending = whatsnew.pending(st.get("seen", ()), self.client.sdk)
        at = None if stored else st.get("at")
        offer = opening(bool(st.get("offer")), at, pending,
                        lambda pane: main is not None and callout.find(main, pane) is not None)
        self.tour_offered = (key, offer)
        return offer

    def paint_badge(self) -> None:
        """The title row's badge (BADGES), and with it L in the footer."""
        if getattr(self, "badge", None) is None:
            return   # not mounted yet
        kind, found = self.tour_offer()
        text = BADGES[kind].format(n=sum(f.where != whatsnew.ADVANCED for f in found)) if kind else ""
        if self.badge.text != text:
            self.badge.text = text
            self.badge.update(text)
            self.badge.display = bool(text)
            self.refresh_bindings()

    def action_tour(self) -> None:
        """Alt+T, or a click on the badge: a tour the app quit in the middle of resumes at the
        dialog it was at (Q122); the whole tour's invite, or a top-up's, opens again; with
        only advanced features new, their release notes."""
        if self.under_dialog():
            return
        self.take_tour()

    def take_tour(self) -> None:
        """What Alt+T, or a click on the badge, does (action_tour)."""
        if not self.badge.display:
            return
        kind, found = self.tour_offer()
        at = self.client.tour_state().get("at") or ""
        if kind == PAUSED and at.startswith(f"{TOPUP}:"):
            self.begin_topup(at.partition(":")[2])
        elif kind == PAUSED:
            self.tour = Tour(self.client.sdk)
            self.tour.resume(at.partition(":")[2])
            self.tour_showing = None
            self.show_tour()
        elif kind == TOUR:
            self.push_screen(TourInvite(), self.offer_answered)
        elif kind == TOPUP:
            self.push_screen(TourInvite(upgrade_text(found)), self.topup_answered)
        elif kind == NOTES:
            self.begin_topup()
        self.paint_badge()

    def show_tour(self) -> None:
        """The tour's dialog as it stands (tour.Tour.follow): a centred one pushed (the
        principles, the release notes), or a callout painted beside its pane on the main
        screen. Painted again only when the dialog or its text changes. A centred one waits
        while the person is typing (a text box with focus and something in it), so no key
        meant for the box lands in it."""
        tour = self.tour
        if tour is None or not self.screen_stack:
            return
        main = self.screen_stack[0]
        s = next((x for x in self.sessions if x["id"] == tour.sid), None) if tour.sid else None
        # not running, whatever the reason: a host killed or crashed records none (tutorial.stopped)
        why = (tutorial.stopped(s) or "the demo has stopped") if s is not None and not self.running(tour.sid) else None
        facts = self.client.tutorial()
        tour.follow(facts, lambda pane: callout.find(main, pane) is not None, why)
        stop = tour.stop
        if stop is not None and stop.id == "answer" and tour.kind == TOUR:
            self.next_question(facts)
        text = tour.text(stop) if stop else ""
        if tour.dead:   # the demo gone or stopped: one line, and Next to the release notes
            text += f"\n\n{tour.dead[0].upper()}{tour.dead[1:]}: Next goes to the release notes."
        nxt = stop is not None and (stop.advance in (whatsnew.NEXT, whatsnew.WAIT) or tour.dead is not None)
        # Next off until a wait dialog's wait is over; the action button, until it can act (#174)
        ready = stop is None or stop.advance != whatsnew.WAIT or tour.ready or tour.dead is not None
        act = stop.button if stop is not None and tour.kind == TOUR and not tour.dead else ""
        can = bool(act) and self.tour_can(stop, facts)
        showing = (stop.id, text, nxt, act) if stop else None
        if showing == self.tour_showing:
            for shown in main.query(TourCallout):   # the inbox's rows it keeps clear of may have grown
                shown.enable(ready, can)
                shown.place()
            return
        typing = isinstance(main.focused, (TextArea, Input)) and bool(
            main.focused.text if isinstance(main.focused, TextArea) else main.focused.value)
        if stop is not None and stop.pane is None and typing:
            return   # tried again at the next refresh
        same = stop is not None and self.tour_showing is not None and self.tour_showing[::2] == showing[::2]
        self.tour_showing = showing
        found = list(main.query(TourCallout))
        if same and found:   # its text alone changed
            found[0].say(text)
            found[0].enable(ready, can)
            return
        self.drop_callouts(found)
        self.client.tour_at(tour.where())   # kept as it goes: a pause, or quitting, never loses it
        if stop is None:
            self.tour = None
            self.restore_inbox()
            self.paint_badge()
            return
        if tour.kind == TOUR or stop.id == "notes":   # a top-up's dialog counts once passed (passed)
            self.client.see_features(tour.shown(stop), whatsnew.running_version() if stop.id == "notes" else None)
        if stop.id == "principles":
            self.push_screen(TourStop(stop.title, text), self.tour_answered)
        elif stop.id == "notes":   # an upgrader's: every release since the last notes seen (Q121 B)
            notes = whatsnew.since(tour.notes_seen) if tour.kind == TOPUP else whatsnew.this_release()
            self.push_screen(TourNotes(text, notes), self.tour_answered)
        else:
            main.mount(TourCallout(stop.pane, text, next=nxt, keep=tour.sid or None, kinds=tour_rows.get(stop.id, ()),
                                   scrolled=self.tour_scrolled, act=act, ready=ready, act_ready=can,
                                   shun=tour_shun.get(stop.id), also=tour_lit.get(stop.id, ())))

    def tour_scrolled(self, was: float) -> None:
        """A tour step scrolled the inbox to its rows: where it was before the first, kept to put
        back as the tour ends (restore_inbox), the person's place and cursor in sight again."""
        if self.inbox_scroll is None:
            self.inbox_scroll = was

    def restore_inbox(self) -> None:
        """The tour over, finished or ended with Esc: the inbox back where it was before a step
        scrolled it."""
        was, self.inbox_scroll = self.inbox_scroll, None
        if was is not None and (found := self.screen_stack[0].query("#items")):
            found.first().scroll_to(y=was, animate=False, immediate=True)

    def passed(self) -> None:
        """Next on a top-up's dialog: its tips count as seen now, not as it showed, so one paused
        there and resumed after a restart still has them to show."""
        tour = self.tour
        if tour.kind == TOPUP and tour.stop is not None and tour.stop.id != "notes":
            self.client.see_features(tour.shown(tour.stop))

    def drop_callouts(self, found: list) -> None:
        """Callouts taken away. Focus on one's Next goes nowhere, not to the next in the chain
        (often the answer box, where Enter, meant as Next again, would type): the next Next
        callout takes it, and meanwhile Alt+T and the app's keys are the app's."""
        main = self.screen_stack[0]
        for old in found:
            if main.focused is not None and old in main.focused.ancestors_with_self:
                main.set_focus(None)
            old.remove()

    def tour_answered(self, answer: str | None) -> None:
        """A centred dialog of the tour answered: Next, pause (Esc), or, for the notes, closed
        (Alt+N: then New session)."""
        if self.tour is None:
            return
        if answer == "pause":   # Esc: asked first, and staying shows the dialog again
            self.ask_leave_tour(stay=self.reshow_tour)
            return
        self.passed()
        self.tour.next()
        self.show_tour()
        if answer == "new":   # whatever has focus behind it: N on the notes said so
            self.push_screen(self.spare(NewSession), self.launch_new)

    def reshow_tour(self) -> None:
        """The tour's dialog painted again, as it stands: a centred one dismissed by an Esc
        whose LeaveTour said stay."""
        self.tour_showing = None
        self.show_tour()

    @on(TourCallout.Act)
    def tour_act(self, event: TourCallout.Act) -> None:
        """A callout's action button (Doug, #174): what its step asks, done for the person as
        they would do it, so the tour moves on as it would for them."""
        event.stop()
        tour = self.tour
        stop = tour.stop if tour is not None else None
        if stop is None or not self.tour_can(stop, self.client.tutorial()):
            return
        sid = tour.sid
        if stop.id == "create":
            self.new_session()
        elif stop.id in TOUR_PICKS:   # a click on the row
            keys = self.tour_rows(sid, TOUR_PICKS[stop.id])
            if keys:
                self.tour_pick(keys[0])
                self.saw(sid, keys[0].partition("|")[2] or None)
        elif stop.id in ("answer", "ask"):   # typed, then Ctrl+Enter, or for the conversation Alt+S
            if not self.answer.text.strip():
                self.answer.text = tutorial.ANSWER if stop.id == "answer" else tutorial.ASK
            self.action_submit(stop.id == "ask")
        elif stop.id == "send":   # Ctrl+S's own path, less its Ctrl+Enter hint: this is the Send button's
            self.action_send_session(hint=False)
        elif stop.id == "close":   # Delete in the inbox
            self.items_table.focus()
            self.action_close_question()
        elif stop.id == "end":
            self.screen_stack[0].query_one("#end", Button).press()

    def tour_can(self, stop: whatsnew.Stop, facts: dict | None) -> bool:
        """Whether a step's action button can be pressed yet: what it does can be done now."""
        sid, picked = self.tour.sid, self.selected
        mine = picked is not None and picked[0] == sid
        if stop.id == "create":
            return facts is None
        if not sid or facts is None:
            return False
        if stop.id in TOUR_PICKS:
            return bool(self.tour_rows(sid, TOUR_PICKS[stop.id]))
        if stop.id == "answer":
            return mine and picked[1] in facts["unanswered"]
        if stop.id == "send":
            return facts["queued"] and not facts["sent"]
        if stop.id == "close":
            item = mine and picked[1] and self.client.item(*picked)
            return bool(item and item["kind"] == "decision" and item["status"] != "closed")
        if stop.id == "ask":
            return self.viewing == sid
        return stop.id == "end" and self.current_session() == sid

    def tour_rows(self, sid: str, kind: str) -> list[str]:
        """The keys of the demo's inbox rows whose refs are of `kind` ("" its conversation's),
        by number: Q1 first, as the buttons say, wherever it sorts."""
        ordered = self.items_table.ordered_rows
        keys = [str(ordered[i].key.value) for i in callout.needed(ordered, sid, (kind,))]
        return sorted(keys, key=lambda k: int(k.partition("|")[2][1:] or 0))

    def tour_pick(self, key: str, focus: bool = True) -> None:
        """An inbox row selected as the person's click on it selects it (settle): focus on the
        inbox with it, unless `focus` is off (the next question, the answer box kept)."""
        table = self.items_table
        if key not in table.rows:
            return
        if focus:
            table.focus()
        table.show_cursor = True
        table.move_cursor(row=table.get_row_index(key), animate=False)
        self.settle()

    def next_question(self, facts: dict | None) -> None:
        """The answering step (Doug, #174): as the question selected has its answer queued,
        the other one still unanswered is selected, the answer box kept. Once, as it's
        queued: a question picked again later, to revise its answer, stays picked."""
        picked, sid = self.selected, self.tour.sid
        left = tuple(facts["unanswered"]) if facts else ()
        was, self.tour_unanswered = self.tour_unanswered, left
        if was is None or not left or len(left) >= len(was) or not (
                picked and picked[0] == sid and picked[1] in was and picked[1] not in left):
            return
        self.tour_pick(f"{sid}|{facts['unanswered'][0]}", focus=False)

    @on(TourCallout.Next)
    def tour_next(self, event: TourCallout.Next) -> None:
        if self.tour is not None:
            self.passed()
            self.tour.next()
            self.show_tour()

    def end_tour(self) -> None:
        """Esc on the tour, at any time (Doug, #101 4: esc_ends_tour): it ends there, for good.
        Nothing is kept to resume (tour_at cleared), and every feature it would have shown
        counts as seen (not an absent pane's, kept for when it's there), so the badge offers nothing. The demo, if any, keeps running for Stop &
        Forget; `claude-wheelhouse tutorial` offers the tour afresh."""
        tour, self.tour, self.tour_showing, self.tour_unanswered = self.tour, None, None, None
        if tour is None:
            return
        self.drop_callouts(list(self.screen_stack[0].query(TourCallout)))
        self.restore_inbox()
        self.client.tour_at(None)
        main = self.screen_stack[0]   # what it would have shown (Tour.shown): an absent pane's features stay pending
        here = offered(whatsnew.pending((), self.client.sdk, tour.features), lambda pane: callout.find(main, pane) is not None)
        self.client.see_features([f.id for f in here if f.where not in tour.absent], whatsnew.running_version())
        self.notify(f"Tour ended. {tutorial.AGAIN}.")
        self.paint_badge()

    def paint_session_info(self) -> None:
        """The current session's description, under the list, and its buttons' captions and
        states: Park's, and the conversation buttons' (D20)."""
        sid = self.current_session()
        s = next((x for x in self.sessions if x["id"] == sid), None)
        text = self.describe(s) if s else self.describe_all()
        if text.plain != getattr(self, "_info_text", None):
            self._info_text = text.plain
            self.session_info.update(text)
        # only a session run in the wheelhouse has an activity: a tab's would be two blank rows
        self.session_activity.display = bool(s) and runner(s) == "sdk"
        activity = self.activity_line(s) if s else ""
        if activity != getattr(self, "_activity_text", None):
            self._activity_text = activity
            # plain: the session's own words, never markup. A host's crash in red (#381)
            self.session_activity.update(Text(activity, style=VOICE["crash"] if activity.startswith("stopped:") else ""))
        before = [b.display for b in self.session_controls]
        for grid, buttons in ((self.session_buttons, self.lifecycle_buttons(s)),
                              (self.conversation_buttons, self.controls(s))):
            for args in buttons:
                show_button(grid, *args)
            grid.display = any(shown for *_, shown in buttons)   # none: no blank row for it either
        if [b.display for b in self.session_controls] != before:
            self.refit()   # rows of buttons more or less under the description
        for menu in self.screen_stack:   # a session's menu open (#125): its buttons as they are now
            if type(menu) is SessionMenu and (m := next((x for x in self.sessions if x["id"] == menu.sid), None)):
                menu.paint(self.session_menu_buttons(m))

    def describe_all(self) -> Text:
        """With no session selected: what the inbox shows, every session's items, in counts."""
        states = [self.state(s) for s in self.sessions]
        t = Text("All sessions", style="bold #ffd300")
        n = len(states)
        counts = [f"{n} session{'' if n == 1 else 's'}"] + [f"{k} {what}" for what in ("active", "parked")
                                                             if (k := states.count(what))]
        t.append("\n" + " · ".join(counts), style="#777777")
        t.append("\n\nThe inbox shows every session's items. Click a session to filter to it "
                 "and act on it; click it again, or Esc, for all sessions.")
        return t

    def describe(self, s) -> Text:
        """A session's description: what the old Sessions tab's row and synopsis showed."""
        st = self.shown_status(s["id"])
        t = Text(self.display_name(s), style="bold #ffd300")
        t.append("\n")
        t.append(st, style=STATUS_STYLE[st])
        if s["parked"]:
            t.append(" · parked", style="#777777")
        if self.stale(s["id"]):
            t.append(" · needs relaunch", style="bold #ff2a6d")
        where = ("shell tab" if s["shell"] else "in the wheelhouse") if runner(s) == "sdk" else "tab"
        t.append(f" · {where} · {mode(s)}", style="#777777")
        if s["ticket"]:
            t.append(f"\n{s['ticket']}", style="#05d9e8")
        t.append(f"\n{s['cwd']}", style="#777777")
        counts = [f"{n} {what}" for n, what in ((s["open_questions"], "open Q or C"), (s["running"], "running"),
                                                 (s["unseen_decisions"], "unseen D"), (s["drafts"], "queued")) if n]
        if counts:
            t.append("\n" + " · ".join(counts))
        t.append("\n\n")
        if s["synopsis"]:
            t.append(s["synopsis"])
        elif s["brief"]:
            t.append("Brief: ", style="#777777")
            t.append(s["brief"])
        else:
            t.append("No synopsis yet.", style="#777777")
        return t

    def activity_line(self, s) -> str:
        """What a session run in the wheelhouse is doing now, for the line under its description;
        once it has stopped, why, if its host crashed (#381): only a crash leaves a reason."""
        activity = s["activity"] or ""
        return activity if runner(s) == "sdk" and (self.running(s["id"]) or activity.startswith("stopped:")) else ""

    # selection

    @on(DataTable.RowSelected, "#session-list")
    def pick_session(self, event: DataTable.RowSelected) -> None:
        """Follow the session; a dead one is offered a relaunch, unless it's parked: a parked
        session is dead as often as not, and selecting it is how to reach its buttons."""
        self.settle()
        sid = event.row_key.value
        if (self.filter_sid, self.selected) != (sid, (sid, None)):   # a click's highlight may have followed it
            self.follow(sid)
        else:   # followed already: as following it, the pane goes to the newest turn
            self.call_after_refresh(self.detail_scroll.scroll_end, animate=False)
        if not any(s["id"] == sid and s["parked"] for s in self.sessions):
            self.offer_relaunch(sid)

    @session_action
    def offer_relaunch(self, sid: str) -> None:
        """Selecting a session that has died (shown red) offers to bring it back."""
        if self.statuses.get(sid) != "dead" or isinstance(self.screen, Confirm):   # a double-click's second
            return   # click selects it again before its first offer shows; done slowly, it's the dialog's
        s = self.row(sid)
        name = s["name"] or os.path.basename(s["cwd"]) or short(sid)
        self.push_screen(Confirm(f"{name} isn't running. Relaunch it?"),
                         lambda yes: yes and self.relaunch(sid))

    @session_action
    def relaunch(self, sid: str) -> None:
        self.pressing(sid, "relaunch", lambda: self.client.relaunch(sid))

    @on(Button.Pressed, "#relaunch")
    @session_action
    def relaunch_pressed(self) -> None:
        """Relaunch (Unpark on a parked session), in one press: one that isn't running comes
        back where it left off, unparked; a running one is stopped, a host or a tab's Claude
        Code, then started again on the conversation, asked first only if it's mid-turn
        (that turn is lost), or offered Compact first if its context is large. The
        first-press dialog first, until answered (first_press), on the session pressed on."""
        self.settle()
        sid = self.current_session()
        if sid:
            self.first_press("relaunch", lambda: self.relaunch_now(sid), sid)

    @session_action
    def relaunch_now(self, sid: str) -> None:
        """relaunch_pressed's Relaunch, on the session it was pressed on (first_press)."""
        s = self.row(sid)
        host = (s["claude_pid"], s["claude_start"])
        if sid in self.relaunching:
            self.notify("already relaunching: " + ("compacting first" if sid in self.client.compacting
                                                   else "waiting for it to stop"), severity="warning")
        elif self.statuses.get(sid) == "dead":
            self.relaunch(sid)
        elif self.statuses.get(sid) == "starting":
            self.notify("it's still starting: Relaunch once it's running", severity="warning")
        elif self.client.compact_first(sid):
            self.push_screen(RelaunchChoice(
                f"Relaunch {self.label(sid)}? Its context is {s['context_tokens'] // 1000}k tokens, which a "
                "restart writes to the prompt cache again whole. Compact first: it's asked what to keep, "
                "compacted with that, then relaunched. Or relaunch now: its host stops, interrupting any "
                "turn under way, and starts again on the same conversation."),
                lambda how: how and self.stop_host(sid, host, compact=how == "compact"))
        elif self.busy(sid):
            self.push_screen(Confirm(f"Relaunch {self.label(sid)}? It's mid-turn: it stops, losing that turn, "
                                     "and starts again on the same conversation."),
                             lambda yes: yes and self.stop_host(sid, host))
        else:
            self.stop_host(sid, host)

    @session_action
    def stop_host(self, sid: str, host: tuple, compact: bool = False) -> None:
        """Stop the session's host, if it is still the one the confirm was about: the hub
        starts it again once it has gone (hub.Hub.stop_host). Compacting first, the hub
        stops it once the session is compacted (hub.Hub.compact_then_relaunch)."""
        stop = self.client.compact_then_relaunch if compact else self.client.stop_host
        self.pressing(sid, "relaunch", lambda: stop(sid, host))

    async def action_quit(self) -> None:
        """Ctrl+Q, or the palette's Quit: always asked first, on No, so a mistaken Ctrl+Q (meant
        as Alt+Q), and the Enter or typing behind it, quits nothing (#296). Ctrl+Q again, while
        it asks, quits. The one dialog says what quitting leaves: unsaved doc edits lost, and a
        relaunch not yet carried through (a host stopped and not yet started again would stay
        dead; any whose host has gone is started now). The daemon carries a Relaunch on by
        itself, so through it that isn't said."""
        self.refresh_data()
        said = ["Quit the wheelhouse? Sessions carry on without it."]
        if self.doc_edits:
            said.append(f"Unsaved edits in {', '.join(sorted(os.path.basename(p) for p in self.doc_edits))} "
                        "will be lost.")
        relaunching = set() if self.client.remote else self.relaunching
        stopping = ", ".join(self.display_name(self.row(sid)) for sid in relaunching
                             if sid not in self.client.compacting)
        compacting = ", ".join(self.display_name(self.row(sid)) for sid in relaunching
                               if sid in self.client.compacting)
        if stopping:
            said.append(f"Still relaunching {stopping}: its host hasn't stopped yet, and quitting leaves it "
                        "stopped. (Relaunch brings it back.)")
        if compacting:
            said.append(f"{'Also c' if stopping else 'C'}ompacting {compacting} first, to relaunch it once "
                        f"compacted. It keeps running; it is relaunched only if the wheelhouse is open within "
                        f"{COMPACT_RELAUNCH_WAIT // 60} minutes of Relaunch.")
        self.push_screen(QuitConfirm(" ".join(said)), lambda yes: yes and self.exit())

    def follow(self, sid: str) -> None:
        """Filter the items to the session and highlight its conversation row, so the right
        pane follows the conversation rather than whichever question comes first. The
        session list's highlight shows again if none was selected (D20)."""
        self.filter_sid = self.followed = sid
        self.selected = (sid, None)
        self.prompts_selected(sid)
        self.picked = self.selected   # the person's own: a turn arriving in it moves the tour on (paint_detail)
        self.items_table.show_cursor = True   # hidden by a pick elsewhere (unselect): its row is the conversation's
        self.detail_note = None
        self.each_pane("showing", sid, None)
        table = self.session_list
        if not table.show_cursor:
            with table.prevent(DataTable.RowHighlighted):   # the app's move, as highlight_session's
                if sid in table.rows:
                    table.move_cursor(row=table.get_row_index(sid), animate=False)
                table.show_cursor = True
            self.sessions_cursor = self.current_session()
            self.paint_session_info()
        self.retarget()
        self.paint_items()
        self.each_pane("tick")   # the stats pane: this session's alone now (stats_sid)
        self.call_after_refresh(self.detail_scroll.scroll_end, animate=False)

    @on(DataTable.RowHighlighted, "#items")
    @on(DataTable.RowHighlighted, "#session-list")
    def highlighted(self) -> None:
        """The person moving a list's highlight, handled late: whatever settle hasn't
        already. A refresh never posts one (see fill), so text being typed is never swapped
        under them."""
        self.settle()

    def settle(self) -> None:
        """One settle step (Q35): the two lists' cursors are the source of truth. An arrow
        moves a cursor at once, but its highlight is handled later, after any key behind it
        in a burst, so every action, and the accessors they read (composing, context_session,
        bar_item), settle first. A cursor where the app didn't leave it is the person's move:
        in the session list that session is followed (as a click does, though only Enter or a
        click offers to relaunch a dead one); in the items that row is selected."""
        if not hasattr(self, "items_table"):   # before the widgets exist
            return
        sid = self.current_session()
        if sid is not None and sid != self.sessions_cursor:
            self.sessions_cursor = sid   # first: following repaints, and may settle again
            if sid != self.filter_sid:
                # an items move pending is in the list following replaces: it's superseded, never
                # selected, here or by a settle within follow
                self.items_cursor = self.items_table.cursor_key()
                self.follow(sid)
            self.paint_session_info()
        key = self.items_table.cursor_key()
        if key is not None and key != self.items_cursor:
            self.items_cursor = key
            self.select_row(key)
            self.picked = self.selected   # the person's own pick: looked at for DWELL, what it opens the tour sees (dwelt)
            # what the selection held re-sorts now, not at the next tick (ranked): a settled
            # item sinks as the key that moved on lands, so the keys behind it act on the same rows
            self.paint_items()

    def select_row(self, key: str) -> None:
        sid, ref = key.split("|")
        if key != self.peeked:
            self.peeked = None
        if self.selected != (sid, ref or None) or self.shown_doc is not None:
            self.shown_doc = None   # a module's doc gives way, even to the item it showed over (#281)
            self.selected = (sid, ref or None)   # an unseen decision is seen once looked at (dwelt)
            self.detail_note = None
            self.retarget()
            self.paint_detail()
            self.each_pane("tick")
            self.each_pane("showing", sid, ref or None)   # the PRs pane's highlight on it, or hidden (#148)
            if self.detail_follows:
                self.call_after_refresh(self.detail_scroll.scroll_end, animate=False)

    @on(DataTable.RowSelected, "#items")
    def open_thread(self, event: DataTable.RowSelected) -> None:
        self.settle()
        sid, ref = event.row_key.value.split("|")
        self.saw(sid, ref or None)
        if ref:
            self.open_full(sid, ref)
        else:   # the conversation is already in the pane: Enter goes to its box, at once
            self.screen.set_focus(self.answer)

    def open_full(self, sid: str, ref: str) -> None:
        """An item full screen: a doc item's DocView, any other's ThreadView."""
        item = self.client.item(sid, ref)
        self.push_screen(DocView(sid, ref) if item is not None and item["kind"] == "doc" else ThreadView(sid, ref))

    def highlight_session(self, sid: str | None) -> None:
        """Keep the session list's highlight on the session in context: one current session
        (D20). The app's move, not the person's: it filters nothing. With none selected
        (unfiltered) there is no highlight to move, whatever item is selected."""
        table = self.session_list
        if table.show_cursor and sid in table.rows and sid != self.current_session():
            with table.prevent(DataTable.RowHighlighted):
                table.move_cursor(row=table.get_row_index(sid), animate=False)
            self.sessions_cursor = sid
            self.paint_session_info()

    @on(ItemList.MarksChanged)
    def marks_changed(self) -> None:
        self.paint_items()

    def action_clear_filter(self) -> None:
        if self.deny_back():
            return
        if self.focused is self.answer and not self.answer.text.strip() and self.doc_quotes.pop(self.box_target, None):
            self.paint_quote()   # Esc in an empty box under a doc: its quote dropped, the comment general
            return
        if self.screen.selections:   # a text selection first, as the screen's own Esc does
            self.screen.clear_selection()
            return
        self.settle()
        if self.items_table.marked:   # Esc drops a multi-selection first
            self.items_table.set_marks(set())
            return
        if self.away_window is not None and not self.away_woken:   # then the card of what happened while away, before
            self.dismiss_away()                                     # the filter; the Esc that brought it goes on to the filter
            return
        self.unfilter()

    def deny_back(self) -> bool:
        """Esc while Deny's reason shows on the screen in front, wherever focus is (a click
        may have taken it from the box): back to the buttons, nothing sent."""
        open_ = [r for r in self.screen.query(DenyReason) if r.target is not None]
        for r in open_:
            r.action_back()
        return bool(open_)

    def unfilter(self) -> None:
        """All sessions: Esc, or a click on the selected session or the session list's title (SessionList)."""
        self.clear_filter()
        self.paint_items()
        self.retarget()
        self.each_pane("tick")   # the stats pane: every session's totals now (stats_sid)

    def clear_filter(self) -> None:
        """No session selected: every session's items, and no highlight in the session list,
        so no current session for its buttons and keys (D20) until one is picked again. A
        conversation shown stays: its row is in the unfiltered inbox too (#192)."""
        self.filter_sid = None
        self.session_list.show_cursor = False
        self.sessions_cursor = None
        self.prompts_selected(None)
        self.paint_session_info()

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        """Alt+V's two bindings: only the one that applies shows in the footer, and runs. A doc's keys
        (Ctrl+L, its tabs') only while a doc item shows, so they fall through otherwise."""
        if action == "show_finished":
            return parameters[0] != self.show_finished
        if action in ("doc_tab", "doc_layout"):   # only while a doc item shows: tabbed, for its tabs
            return self.doc_here()[1] is not None and (action == "doc_layout" or self.doc_layout == TABBED)
        if action == "open_in_browser":   # Alt+Shift+B: only while a doc shows (#436)
            return self.doc_in_front() is not None
        if action == "tour":   # Alt+T: only while the badge offers something
            return bool(getattr(self, "badge", None) and self.badge.display)
        return True

    def under_dialog(self) -> bool:
        """A dialog in front: the app's own keys (New, Adopt, F1 and the rest) are dropped rather than
        open something over it; from a text box under none they act, each having a modifier (#189)."""
        return isinstance(self.screen, Dialog)

    def action_show_finished(self, show: bool) -> None:
        if self.under_dialog():
            return
        self.show_finished = show
        self.notify("showing finished items" if show else "hiding finished items")
        self.refresh_bindings()
        self.paint_items()

    @session_action
    def action_close_question(self) -> None:
        """Delete or Backspace in the item list: the person's call. It closes the highlighted
        question or decision, or dismisses a settled task or subagent (store.standing). It only
        ever closes: a finished one held in sight as its session finished it (F off) goes now,
        as if closed here, and one shown with F stays, with a word that Ctrl+R reopens it
        (action_recall). It moves at once, not sinking (D33)."""
        self.settle()
        if isinstance(self.focused, (TextArea, Input)):
            return
        if self.screen is self.screen_stack[0] and not self.items_table.show_cursor:
            return   # the highlight hidden (#148): nothing in the inbox is picked, so nothing to close
        if self.undoing and self.screen is self.screen_stack[0]:   # rows half back: its family not read yet
            self.notify(UNDO_LANDING.format(key="Delete"), severity="warning")
            return
        if self.items_table.marked and self.screen is self.screen_stack[0]:
            self.close_marked()
            return
        target = self.composing()[1]
        item = target and target[1] and self.client.item(*target)
        if not item:
            return
        if not closable(item):
            what = "a running subagent" if item["kind"] == "agent" else f"a {item['kind']}"
            self.notify(f"{item['ref']} is {what}: its status is the session's to set", severity="warning")
            return
        verb = "closed" if item["kind"] in CLOSABLE else "dismissed"
        if standing(item) == "finished" and (self.show_finished or pinned(item)):   # a pinned one shows anyway
            self.notify(f"{item['ref']} is {verb} already: Ctrl+R reopens it")
            return
        family, opened = self.family(item), [item["ref"]] if open_question(item) else []
        if pinned(item):   # kept out of reach of clearing the inbox: deleted only once the person says so (No the default)
            awaiting = (item["session_id"], item["ref"]) in self.client.inbox(item["session_id"]).awaiting
            self.push_screen(Confirm(pinned_prompt(item, awaiting, family) + open_questions_said(opened)),
                             lambda yes: yes and self.close_pinned(item, family))
            return
        if family:   # it goes with its children, finished or not, a running one orphaned, once the person says so
            self.push_screen(Confirm(family_prompt([item], family) + open_questions_said(opened)),
                             lambda yes: yes and self.close_family(item, family))
            return
        if open_question(item):   # the person's still to answer it: asked first, as a family is
            self.push_screen(Confirm(f"Delete open question {item['ref']} ({item['title']})? Ctrl+Z undoes it."),
                             lambda yes: yes and self.dismiss_now(item, verb))
            return
        if open_pr(item) or open_mr(item):   # off the inbox only: say so before it goes
            self.push_screen(Confirm(f"Delete {item['ref']} ({item['title']})? It stays open on {prs.forge(ordering.field(item, 'body'))}."),
                             lambda yes: yes and self.dismiss_now(item, verb))
            return
        self.dismiss_now(item, verb)

    def dismiss_now(self, item, verb: str) -> None:
        """Delete on an item with nothing to ask first (or asked): closed or dismissed now, off
        the thread (delete_off_thread)."""
        def landed(done: list) -> None:
            if done:   # not one finished already, only let go of
                self.undoable(f"{verb} {item['ref']}", [item])
            self.notify(f"{verb} {item['ref']}" + deleted_hint(self.show_finished, bool(done)))
        self.delete_off_thread([(item, [])], landed)

    def send_off(self, call: Callable[[], object], landed: Callable[[object], None] | None = None,
                 failed: Callable[[], None] | None = None, settled: Callable[[], None] | None = None,
                 shown: bool = False) -> None:
        """Acknowledge, then work (#385). The caller has painted what the press does already (a
        busy button, the row's change, the box cleared); call, the daemon command, goes on the
        command lane: a worker thread, one command at a time in the order asked (each waits for
        those sent before it, and a Delete asked after it waits for it), what it changed fetched
        there too (deferred, fetch_now). Then on the UI thread, as typed (as_typed): the fetch shown
        (land), settled(), and what came of it: landed(result) if it was done, else failed() to
        undo the acknowledgement, and what went wrong said; then the refresh. A key typed
        behind it waits for it to land (land), unless shown: what it changes is shown already
        (RemoteClient.expect), so the keys behind read that. In process, or
        through a client with no threads of its own (a test's), the call is made at once, its
        write the store's own."""
        at = next(self.act_numbers) if self.acting is None else self.acting
        if not self.client.remote or getattr(self.client, "synchronous", True):
            try:
                result = call()
            except Exception as e:   # said as sent_landed says it
                result = e
            self.as_typed(at, lambda: self.sent_landed(result, landed, failed, settled))
            return
        waits = list(self.calls)   # a Delete's or Ctrl+Z's; the commands before it run first on the lane (on_lane)
        made = threading.Event()
        self.sending.append(made)
        if not shown:
            self.holding.add(made)

        def work() -> None:
            result: object = None

            def land() -> None:
                self.sending.remove(made)
                self.holding.discard(made)
                if self.is_running and self.screen_stack:   # not as the app closes
                    self.client.land()
                    self.as_typed(at, lambda: self.sent_landed(result, landed, failed, settled))
                    self.let_behind()
            try:
                if not self.wait_turn(waits):
                    return   # the app closed first: never sent
                try:
                    with self.client.deferred():
                        result = call()
                except Exception as e:   # the daemon lost, the session gone, the item answered meanwhile
                    result = e
                self.client.fetch_now()   # one that fails is left to the refresh (RemoteClient.fetch_now)
            finally:   # whatever went wrong, the lane moves on and the key behind isn't held
                made.set()
                if not self.post_soon(land):
                    self.sending.remove(made)
                    self.holding.discard(made)
        self.on_lane(work)

    def on_lane(self, job: Callable[[], None]) -> None:
        """job run on the command lane, after those asked before it: one worker runs them all in
        turn (drain_lane), so however many queue on a daemon that hangs, commands and Deletes
        (delete_off_thread), they hold one thread of the pool, never the rest (a conversation's
        read, a spawn)."""
        with self.lane_lock:
            self.lane_jobs.append(job)
            if self.lane_running:
                return
            self.lane_running = True
        self.run_worker(self.drain_lane, thread=True, group="lane", exit_on_error=False)

    def drain_lane(self) -> None:
        """on_lane's jobs, in the order asked, until none is left. One that raises is logged and
        the next still runs: its own finally has landed it (send_off)."""
        while True:
            with self.lane_lock:
                if not self.lane_jobs:
                    self.lane_running = False
                    return
                job = self.lane_jobs.pop(0)
            try:
                job()
            except Exception as e:
                self.log.error(f"command lane: {e!r}")

    def wait_turn(self, waits: list[threading.Event]) -> bool:
        """On a worker: each call asked before this one made, however long the daemon takes, so
        they reach it in the order asked. False if the app closes first (lane_closed)."""
        if self.lane_closed.is_set():
            return False
        for before in waits:
            while not before.wait(LANE_TURN):
                if self.lane_closed.is_set():
                    return False
        return True

    def sent_landed(self, result, landed, failed, settled) -> None:
        """send_off's command answered, on the UI thread: as its handler said it when it ran inline."""
        try:
            if settled is not None:
                settled()
            if isinstance(result, Exception):
                said, severity = failure_said(result)
                self.notify(said, severity=severity)
                if failed is not None:
                    failed()
            elif isinstance(result, Done) and not self.told(result).ok:
                if failed is not None:
                    failed()
            elif landed is not None:
                landed(result)
        finally:
            if self.is_running and self.screen_stack:
                self.refresh_data()

    def read_off(self, read: Callable[[], object], landed: Callable[[object], None],
                 failed: Callable[[Exception], None] | None = None) -> None:
        """A read the UI needs (a dialog's data), made off the UI thread (#391): on the command
        lane, after the commands asked before it, so it reads what they did. Then, on the UI
        thread, landed(value), or failed(error), else the error said as send_off says one. In
        process, or through a synchronous client, read at once."""
        def done(value) -> None:
            if not isinstance(value, Exception):
                landed(value)
            elif failed is not None:
                failed(value)
            else:
                said, severity = failure_said(value)
                self.notify(said, severity=severity)

        def reading() -> object:
            try:
                return read()
            except Exception as e:   # the daemon lost or refusing, the session gone
                return e
        if not self.client.remote or getattr(self.client, "synchronous", True):
            done(reading())
            return

        def work() -> None:
            value = reading()
            self.post_soon(lambda: self.is_running and bool(self.screen_stack) and done(value))
        self.on_lane(work)

    def open_after_read(self, title: str, read: Callable[[], object], dialog: Callable[[object], Screen],
                        answered: Callable | None = None, failed: Callable[[Exception], None] | None = None) -> None:
        """A dialog that needs the daemon's data to open (#391): Reading, titled as it, shown at
        once, the read made off the UI thread (read_off), and the dialog built from what it
        brought put in its place. Cancelled meanwhile (Esc), nothing opens; a read that fails
        closes Reading and is said (failed, else as send_off says it). In process, the dialog
        opens at once."""
        waiting = None
        if self.client.remote and not getattr(self.client, "synchronous", True):
            waiting = Reading(title)
            self.push_screen(waiting)

        def in_place(then: Callable[[], None]) -> None:
            """then, in Reading's place: at once with it on top; with another screen over it (a
            prompt that landed meanwhile), once that closes, never popping it. Cancelled, never."""
            if waiting is None:
                then()
            elif waiting not in self.screen_stack:   # cancelled while it read
                return
            elif self.screen is waiting:
                waiting.dismiss(None)
                then()
            else:
                waiting.when_top = lambda: in_place(then)

        def gone(e: Exception) -> None:
            if failed is not None:
                failed(e)
            else:
                said, severity = failure_said(e)
                self.notify(said, severity=severity)
        self.read_off(read, lambda value: in_place(lambda: self.push_screen(dialog(value), answered)),
                      lambda e: in_place(lambda: gone(e)))

    def pressing(self, sid: str, button: str, call: Callable[[], object], ref: str | None = None,
                 landed: Callable[[object], None] | None = None, failed: Callable[[], None] | None = None) -> None:
        """A busy button's command (#107): the button off from the press, shown at once, and the
        command sent (send_off); the button on again if it fails (and failed, the rest undone)."""
        self.press(sid, button, ref)
        self.paint_session_info()
        self.paint_sendbar()

        def undo() -> None:
            self.pressed.pop((sid, button), None)
            if failed is not None:
                failed()
        self.send_off(call, landed, undo)

    def delete_off_thread(self, acts: list, landed: Callable[[list], None]) -> None:
        """Delete's rows off the inbox at once, and the hub's calls on the command lane (on_lane),
        one after another (#234): a call is a daemon round trip, queued behind the hub's tick, so
        twenty took seconds on the UI thread. acts: each (item, its family, [] for none), deleted as
        Delete does (Hub.delete_family, else Hub.close). Until they land their rows stay off
        whatever a refresh brings (going); then landed(done) on the UI thread, done the acts that
        acted, to say and make undoable, and the inbox read again. One that failed comes back,
        with what went wrong said; with every one failed, landed isn't called."""
        keys: set[str] = set()
        for item, family in acts:
            self.item_sink.jump()
            self.repin.add(item_key(item))
            self.deleted |= {item_key(it) for it in [item, *family]}
            # a running child stays, at the top level (spared): never hidden. Nor anything with F on,
            # where a finished row stays in sight: it moves as the call lands
            if not self.show_finished:
                keys |= {item_key(it) for it in [item, *family] if it is item or not spared(it)}
        self.going.update(keys)
        self.deleting += 1
        made = threading.Event()
        self.calls.append(made)
        at = next(self.act_numbers) if self.acting is None else self.acting
        self.paint_items()

        def call(item, family):
            """A pinned one (close_pinned) has its pin cleared first, and put back if the delete fails."""
            sid, ref = item["session_id"], item["ref"]
            if pinned(item) and not (unpinned := self.client.set_pinned(sid, ref, False)).ok:
                return unpinned
            try:
                done = self.client.delete_family(sid, ref) if family else self.client.close(sid, ref, True)
            except Exception:
                if pinned(item):
                    self.client.set_pinned(sid, ref, True)
                raise
            if pinned(item) and not done.ok and done.notices:
                self.client.set_pinned(sid, ref, True)
            return done

        waits = list(self.sending)   # the commands asked before it reach the daemon first (send_off)

        def work() -> None:
            results = []
            try:
                if not self.wait_turn(waits):
                    return   # the app closed first: never sent
                for item, family in acts:
                    try:
                        results.append(call(item, family))
                    except Exception as e:   # ended or gone meanwhile, or the daemon lost: that row comes back
                        results.append(e)
            finally:
                made.set()
            self.post_soon(lambda: self.as_typed(at, lambda: self.deletes_landed(keys, acts, results, landed, made)))
        self.on_lane(work)   # behind the commands asked before it, on the lane's one thread, not a thread each

    def deletes_landed(self, keys: set, acts: list, results: list, landed: Callable[[list], None],
                       made: threading.Event) -> None:
        """delete_off_thread's calls done, on the UI thread: each said, the acts that acted
        given to landed, and the inbox read again, the rows of any that failed back in it."""
        if not self.is_running:   # posted as the app closed (on_unmount waited for the calls): nothing to paint
            return
        done, failed = [], 0
        for item, _ in acts:   # moved at once as it lands, as it would have by the call in place (D33)
            self.item_sink.jump()
            self.repin.add(item_key(item))
        for (item, family), result in zip(acts, results):
            if isinstance(result, Exception):
                failed += 1
                self.notify(str(result) if isinstance(result, (SessionGone, KeyError, ValueError)) else
                            f"{item['ref']} wasn't deleted: {result}", severity="warning")
                continue
            self.told(result)
            if result.ok:
                done.append((item, family))
            elif result.notices:   # couldn't reach the daemon, said by told
                failed += 1
        try:
            if failed < len(acts):
                landed(done)
        finally:
            self.going -= collections.Counter(keys)   # drops those no other Delete holds
            self.writes_landed(made)

    def writes_landed(self, made: threading.Event) -> None:
        """A Delete's or Ctrl+Z's calls landed (delete_off_thread, action_undo): counted off,
        the inbox read again, and once none is under way, the writes that waited (behind_deletes)."""
        self.deleting -= 1
        self.calls.remove(made)
        self.refresh_data()
        self.let_behind()

    def let_behind(self) -> None:
        """The writes that waited (behind_deletes) whose calls have all landed, done in the order
        asked. One that sends calls of its own (a Delete's, or a command on the lane, send_off):
        what was asked after it waits for those too, so Ctrl+Z behind a pin undoes the pin."""
        while self.behind and not self.behind[0][0] & self.calls_under_way():
            under_way = self.calls_under_way()
            _, at, act = self.behind.pop(0)
            self.as_typed(at, act)
            if started := self.calls_under_way() - under_way:
                self.behind = [(waits | started, n, later) for waits, n, later in self.behind]

    def calls_under_way(self) -> set[threading.Event]:
        """The calls under way: a Delete's or Ctrl+Z's, and the commands on the lane."""
        return {*self.calls, *self.sending}

    def as_typed(self, at: int, act: Callable[[], None]) -> None:
        """act done now as the act numbered `at` (self.act_numbers): what it makes undoable replaces
        only an act typed before it, whatever order the calls land in (undoable)."""
        acting, self.acting = self.acting, at
        try:
            act()
        finally:
            self.acting = acting

    def behind_deletes(self, act: Callable[[], None], lane: bool = False) -> bool:
        """A write to the inbox asked while a Delete is landing (delete_off_thread): True, and act
        done once the calls under way when it was asked have landed, in the order asked, so it
        never reaches the hub before the delete it follows (Ctrl+R straight after Delete would
        otherwise reopen, then be closed). act carries what the key acts on, taken as it was
        pressed (#312): a later Delete isn't waited for, nor a move of the cursor followed. With
        lane, the commands on the lane too (send_off): Ctrl+Z's and Ctrl+R's calls are made off it,
        so would otherwise reach the hub before a pin or an Allow typed before them."""
        waits = self.calls_under_way() if lane else set(self.calls)
        if not waits and not self.behind:   # behind another waiting write, it waits its turn too
            return False
        self.behind.append((waits, next(self.act_numbers), act))
        return True

    def close_pinned(self, item, family: list) -> None:
        """Delete confirmed on a pinned item (its children with it, in the same dialog): its pin
        cleared only now, with the delete on the worker thread (delete_off_thread), then it deleted
        as any other, a doc's file left be."""
        if family:
            self.close_family(item, family)
            return
        verb = "closed" if item["kind"] in CLOSABLE else "dismissed"

        def landed(done: list) -> None:
            self.undoable(f"{verb} {item['ref']}", [item])   # its pin back too (restore)
            self.notify(f"{verb} {item['ref']}" + deleted_hint(self.show_finished))
        self.delete_off_thread([(item, [])], landed)

    def toggle_pinned(self, key: str) -> None:
        """The pin column clicked, or Alt+P in the item list: the row's item pinned, or its pin cleared."""
        if not self.behind_deletes(lambda: self.toggle_now(key)):
            self.toggle_now(key)

    def toggle_now(self, key: str) -> None:
        """toggle_pinned's pin, at once or once the deletes before it have landed: the row shows it
        now (expect), the daemon told on the lane (send_off), and the row as it was if that fails."""
        sid, _, ref = key.partition("|")
        item = ref and self.client.item(sid, ref)
        if not item:   # the conversation row, or gone meanwhile
            return
        on = not pinned(item)
        said = f"{'pinned' if on else 'unpinned'} {ref}"
        token = self.client.expect(sid, ref, pinned=on)
        # its cell drawn now: a whole paint sorts every row, a third of a second at 4,000 under load
        # (#385), left to the refresh, which sorts on a worker (prepare_items)
        if key in (table := self.items_table).rows:
            table.update_cell(key, "pin", Text(PIN) if on else Text(UNPINNED, style="dim"))
            getattr(table, "filled", {}).pop(key, None)   # drawn here, not by fill: the next fill compares it afresh

        def landed(_) -> None:
            self.undoable(said, [item])
            self.notify(said)
        self.send_off(lambda: self.client.set_pinned(sid, ref, on), landed,
                      settled=lambda: self.client.expected(token), shown=self.client.remote)

    def action_toggle_pinned(self) -> None:
        self.settle()
        if not isinstance(self.focused, (TextArea, Input)) and self.items_table.show_cursor \
                and (key := self.items_table.cursor_key()):
            self.toggle_pinned(key)

    def family(self, item) -> list:
        """An item's children at any depth, finished or not: what Delete on it takes with it (one
        finished and dismissed would otherwise come back when posted again), or leaves orphaned,
        running (store.family)."""
        return family(self.client.inbox(item["session_id"]).items, item["ref"], parent_of)

    def close_family(self, item, family: list) -> None:
        """Delete confirmed on a parent: each of its children deleted, finished or not, and kept
        off the inbox when it changes, except a running one, which stays at the top level
        (store.spared), then it closed as Delete closes it (Hub.delete_family). At once, as
        Delete is (close)."""
        n, kept = sum(not spared(it) for it in family), sum(map(spared, family))
        said = f"deleted {item['ref']}" + (f" and {n} {'child' if n == 1 else 'children'}" if n else "")

        def landed(done: list) -> None:
            self.undoable(said, [item, *family])
            self.notify(said + (f"; {kept} running kept at the top level" if kept else "") + deleted_hint(self.show_finished))
        self.delete_off_thread([(item, family)], landed)

    def toggle_children(self, key: str) -> None:
        """A parent's + / - clicked: its children hidden or shown again. A child selected as
        they're hidden gives the selection to its parent."""
        self.collapsed ^= {key}
        sid, ref = key.split("|")
        if key in self.collapsed and self.selected and self.selected[0] == sid and self.selected[1]:
            item = self.client.item(*self.selected)
            if item is not None and parent_of(item) == ref:
                self.select_row(key)
        self.paint_items()

    def closing(self, item, closed: bool, status: str | None = None) -> Callable[[], Done]:
        """Close a question or decision (Delete), or reopen it (Ctrl+R): a question as answered,
        a decision as seen, or as `status` (Ctrl+Z, restore). Dismiss a settled task or subagent, or bring it back. At once: no
        sinking, and selected, it moves (D33), the one change that moves a selected item
        (ranked). One finished already only goes, from where it was held while selected. The
        daemon's call returned, for the caller to send (send_off, #391), and closed_shown run as
        it lands (settled), so the move is painted with the change, not before it."""
        return functools.partial(self.client.close, item["session_id"], item["ref"], closed, status)

    def closed_shown(self, item, closed: bool) -> None:
        """closing's change, shown: no sinking, the item moved, and kept in sight if reopened."""
        self.item_sink.jump()
        self.repin.add(item_key(item))
        if closed:
            self.deleted.add(item_key(item))
        else:   # Ctrl+R: in sight for autocleanse's minutes afresh
            self.brought_back[item_key(item)] = datetime.now(timezone.utc)

    def undoable(self, said: str, rows: list) -> None:
        """The person's last act on the inbox, for Ctrl+Z: what it did, said, and each row it
        changed as it stood before (restore). One step: the next act replaces it. Kept by the
        act's number as typed (#312), Deletes landing in any order: the last typed, and for each
        Ctrl+Z still waiting, the last typed before it."""
        self.undos[next(self.act_numbers) if self.acting is None else self.acting] = (said, rows)
        keep = {max(self.undos)} | {max(below) for n in self.undo_waits if (below := [k for k in self.undos if k < n])}
        self.undos = {k: v for k, v in self.undos.items() if k in keep}

    def restore(self, item, acted: list) -> None:
        """Ctrl+Z, on its worker thread (action_undo): an item put back as it stood, from its row
        read before the act. Undeleted, reopened as the status it had (a question open again, not
        answered), finished again if it was, its pin as it was. A running child Delete orphaned
        stays at the top level. Each hub call's result added to acted as (item, closed, Done),
        closed None for a pin, for undo_landed to apply on the UI thread as close would."""
        sid, ref = item["session_id"], item["ref"]
        now = self.client.item(sid, ref)
        if now is None:
            return
        was = standing(item) == "finished"
        if standing(now) == "finished" and item["dismissed"] != DELETED:   # one deleted before stays so
            status = item["status"] if item["kind"] in CLOSABLE else None
            acted.append((item, False, self.client.close(sid, ref, False, status)))
            if was:
                acted.append((item, True, self.client.close(sid, ref, True)))
        elif was:   # Ctrl+R undone
            acted.append((item, True, self.client.close(sid, ref, True)))
        if pinned(now) != pinned(item):
            acted.append((item, None, self.client.set_pinned(sid, ref, pinned(item))))

    def action_undo(self) -> None:
        """Ctrl+Z: the last delete, pin or reopen in the inbox undone, once. A text box's own
        Ctrl+Z (TextArea's undo) comes first, and a dialog in front has its own keys. The hub's
        calls go on a worker thread, as Delete's do (delete_off_thread): Ctrl+Delete's rows come
        back in one go without a stall, and a write asked meanwhile waits for them (behind_deletes)."""
        self.settle()
        if isinstance(self.focused, (TextArea, Input)) or self.screen is not self.screen_stack[0]:
            return
        if self.behind_deletes(self.undo_now, lane=True):   # its act isn't the last until it lands
            self.undo_waits.add(self.behind[-1][1])
            if self.calls:   # a command on the lane alone lands in a moment: nothing to say
                self.notify("Ctrl+Z: once the undo under way lands" if self.undoing else "Ctrl+Z: once the delete under way lands")
            return
        self.undo_now()

    def undo_now(self) -> None:
        """Ctrl+Z's undo, at once or once the delete it followed has landed (behind_deletes): the
        last act typed before it, never one typed after. Once: that act and any before it gone."""
        self.undo_waits.discard(self.acting)
        before = [k for k in self.undos if self.acting is None or k < self.acting]
        if not before:
            self.notify("nothing to undo")
            return
        said, rows = self.undos[max(before)]
        self.undos = {k: v for k, v in self.undos.items() if k > max(before)}
        at = datetime.now(timezone.utc)
        for item in rows:   # back in sight for autocleanse's minutes afresh
            self.brought_back[item_key(item)] = at
        self.deleting += 1
        self.undoing = True
        made = threading.Event()
        self.calls.append(made)

        def work() -> None:
            acted, errors = [], []
            try:
                for item in rows:
                    try:
                        self.restore(item, acted)
                    except Exception as e:   # ended or gone meanwhile: the rest still come back
                        errors.append(e)
            finally:
                made.set()
            self.post(lambda: self.undo_landed(said, acted, errors, made))
        self.run_worker(work, thread=True, group="delete", exit_on_error=False)

    def undo_landed(self, said: str, acted: list, errors: list, made: threading.Event) -> None:
        """action_undo's calls done, on the UI thread: each row moved as close moves it, what
        went wrong said, and the inbox read again."""
        if not self.is_running:
            return
        try:
            for item, closed, done in acted:
                if closed is not None:
                    self.item_sink.jump()
                    self.repin.add(item_key(item))
                    if closed:
                        self.deleted.add(item_key(item))
                self.told(done)
            for e in errors:
                self.notify(str(e) if isinstance(e, (SessionGone, KeyError, ValueError)) else
                            f"not undone: {e}", severity="warning")
            self.notify(f"undone: {said}")
        finally:
            self.undoing = False
            self.writes_landed(made)

    def answer_permission(self, sid: str, ref: str, decision: str, message: str = "") -> None:
        """The person's Allow, Always or Deny: an explicit act, as Delete is, so selected, the
        item moves at once (ranked). Answered from the press (#385): the item shown allowed or
        denied (expect), so its buttons go at once, and come back if the daemon refuses it. One
        that isn't an open permission (answered meanwhile, or the cursor moved off it) is never
        shown answered: the daemon says why, and the keys behind wait for it."""
        self.repin.add(f"{sid}|{ref}")
        item = self.client.item(sid, ref)
        asking = bool(item) and item["kind"] == "permission" and item["status"] == "open"
        token = asking and self.client.expect(sid, ref, status="denied" if decision == "deny" else "allowed")
        self.paint_sendbar()

        def settled() -> None:
            if asking:
                self.client.expected(token)
            self.repin.add(f"{sid}|{ref}")
        self.send_off(lambda: self.client.answer_permission(sid, ref, decision, message),
                      settled=settled, shown=asking and self.client.remote)

    def close_marked(self, closed: bool = True, marks: set | None = None) -> None:
        """Delete on a multi-selection closes its questions and decisions and dismisses its
        settled tasks and subagents (and lets go of a finished one held in sight, as Delete
        does); Ctrl+R brings back its finished ones, of `marks`, the rows marked when it was
        typed. Anything else in it is left alone, and with nothing to act on the marks stay."""
        marks = self.items_table.marked if marks is None else marks
        def acts(it):
            finished = standing(it) == "finished"
            return (not finished or not self.show_finished) if closed else finished
        picked = [it for key in self.items_table.final() if key in marks   # as they'll stand
                  if (it := self.client.item(*key.split("|"))) and closable(it)]
        kept = sum(map(pinned, picked)) if closed else 0   # Delete never takes a pinned one: one at a time
        picked = [it for it in picked if not closed or not pinned(it)]
        kept = f"{kept} pinned kept" if kept else ""
        families = {item_key(it): self.family(it) for it in filter(acts, picked)} if closed else {}
        opened = [it["ref"] for it in filter(acts, picked) if open_question(it)] if closed else []
        if any(families.values()) or opened:   # the children go with their parents, once the person says so
            kids = [c for f in families.values() for c in f]
            parents = [it for it in filter(acts, picked) if families[item_key(it)]]
            asked = family_prompt(parents or list(filter(acts, picked)), kids, len(families))
            self.push_screen(Confirm(asked + open_questions_said(opened)),   # one dialog, however many
                             lambda yes: yes and self.close_picked(list(filter(acts, picked)), families, kept=kept, marks=marks))
            return
        if not picked or not any(acts(it) for it in picked):
            self.notify(("the marked rows are finished already: Ctrl+R reopens them" if picked and closed else
                         f"nothing among the marked rows to {'close' if closed else 'reopen'}") + (f": {kept}" if kept else ""),
                        severity="warning")
            return
        self.close_picked(list(filter(acts, picked)), families, closed, kept, marks)

    def action_mark_finished(self) -> None:
        """Ctrl+A in the item list: every finished row shown marked, the dimmed ones (settled,
        or finished and shown) that Delete can act on, for it to clear them together."""
        self.settle()
        found, _, queued, awaiting = self.client.inbox(self.filter_sid)
        by_key = {item_key(it): it for it in found}
        marks = {k for k in self.items_table.final() if (it := by_key.get(k)) and completed(it, queued | awaiting)}
        if not marks:
            self.notify("no finished rows to mark", severity="warning")
            return
        self.items_table.set_marks(marks)

    def action_delete_completed(self) -> None:
        """Ctrl+Delete in the item list (#235): every completed item in the inbox as filtered
        deleted together, those autocleanse hides included, through Delete's own path
        (delete_off_thread) and with no dialog: the count said, and Ctrl+Z puts them all back.
        One finished already (shown with Alt+V) has nothing left to delete. A parent goes with
        its children, as Delete takes them, only when each is completed too or running (spared,
        left at the top level); one with a child still under way is kept, and said."""
        self.settle()
        if isinstance(self.focused, (TextArea, Input)) or self.screen is not self.screen_stack[0]:
            return
        if self.undoing:   # rows half back: the inbox not read yet
            self.notify(UNDO_LANDING.format(key="Ctrl+Delete"), severity="warning")
            return
        found, _, queued, awaiting = self.client.inbox(self.filter_sid)
        busy = queued | awaiting
        picked = [it for it in found if completed(it, busy) and standing(it, busy) == "settled"
                  and item_key(it) not in self.going]
        families = {item_key(it): self.family(it) for it in picked}
        by_key = {item_key(it): it for it in found}

        def depth(it) -> int:
            n, ref = 0, parent_of(it)
            while ref and (up := by_key.get(f"{it['session_id']}|{ref}")) is not None and n < len(by_key):
                n, ref = n + 1, parent_of(up)
            return n
        acts, taken, kept = [], set(), 0
        for it in sorted(picked, key=depth):   # the outermost first: each takes its children, which then go once
            family = families[item_key(it)]
            if item_key(it) in taken:
                continue
            if any(not completed(c, busy) and not spared(c) for c in family):
                kept += 1
                continue
            acts.append((it, family))
            taken |= {item_key(c) for c in [it, *family] if not spared(c)}
        why = f"{kept} kept: {'its' if kept == 1 else 'their'} children are still under way" if kept else ""
        if not acts:
            self.notify(why or "no completed items to delete", severity="warning")
            return
        self.items_table.set_marks(set())

        def landed(done: list) -> None:
            rows = [r for it, family in done for r in [it, *family]]
            n = sum(1 for r in rows if not spared(r))
            said = f"deleted {n} completed {'item' if n == 1 else 'items'}"
            self.undoable(said, rows)
            self.notify(said + ": Ctrl+Z to undo" + (f"; {why}" if why else ""))
        self.delete_off_thread(acts, landed)

    def close_picked(self, picked: list, families: dict, closed: bool = True, kept: str = "",
                     marks: set | None = None) -> None:
        """The marked rows closed (or reopened), each with its children deleted if it has any
        (families, by row key, confirmed): as Delete does them one at a time. kept: the marked
        pinned ones it left, said with the rest ("1 pinned kept"). marks: the marks it was asked
        on, cleared (any made since stay). Closing, off the thread (delete_off_thread)."""
        self.items_table.set_marks(set() if marks is None else self.items_table.marked - marks)
        if closed:
            self.delete_off_thread([(it, families.get(item_key(it), [])) for it in picked],
                                   lambda done: self.said_picked([it for it, _ in done], families, True, kept))
            return
        calls = [(it, self.closing(it, closed)) for it in picked]   # reopened: on the lane (#391)

        def reopen() -> list:
            answers = []
            for it, call in calls:
                try:
                    answers.append((it, call()))
                except (SessionGone, KeyError):   # ended or gone meanwhile: the rest still go
                    continue
            return answers

        def landed(answers: list) -> None:   # each one's word said, as when they were made here
            done = [it for it, answer in answers if self.told(answer).ok]
            self.said_picked(done, families, closed, kept)
        self.send_off(reopen, landed,
                      settled=lambda: [self.closed_shown(it, closed) for it in picked])

    def said_picked(self, done: list, families: dict, closed: bool, kept: str) -> None:
        """What close_picked did, said, and made undoable."""
        said = {}   # by verb: a task or subagent is dismissed, not closed
        for it in done:
            verb = ("deleted with its children" if families.get(item_key(it)) else
                    "closed" if it["kind"] in CLOSABLE else "dismissed") if closed else "reopened"
            said.setdefault(verb, []).append(it["ref"])
        told = "; ".join(f"{verb} {', '.join(refs)}" for verb, refs in said.items())
        if done:
            self.undoable(told, [r for it in done for r in [it, *families.get(item_key(it), [])]])
        self.notify("; ".join(([told] if told else []) + ([kept] if kept else []))
                    + (deleted_hint(self.show_finished) if closed and done else ""))

    def action_helper(self) -> None:
        """Alt+Q: the helper's drawer, or closed if it's in front. Over another dialog, nothing."""
        if isinstance(self.screen, HelperDrawer):
            self.screen.action_cancel()
        elif not self.under_dialog():
            self.push_screen(HelperDrawer())

    def ask_helper(self, question: str) -> bool:
        """A question to the helper, its claude started at the first (helper.Helper): False if
        there's nothing to ask or an answer is still coming. Its events come back on the loop."""
        if self.helper is None:
            loop = asyncio.get_running_loop()
            self.helper = helper.Helper(lambda event: loop.call_soon_threadsafe(self.helper_said, event),
                                        sdk=self.client.sdk)
        if not self.helper.ask(question):
            return False
        self.helper_log += [{"who": "you", "text": question.strip()}, {"who": "helper", "text": ""}]
        self.helper_reading = ""
        return True

    def helper_said(self, event: "helper.Event") -> None:
        """A helper event, on the loop: the chat brought up to date, and the drawer if it shows.
        An answer that ends while the drawer is closed says so."""
        log = self.helper_log
        answering = bool(log) and log[-1]["who"] == "helper"
        if event.kind == "text" and answering:
            log[-1]["text"] += event.text
            self.helper_reading = ""
        elif event.kind == "tool":
            self.helper_reading = event.text
        elif event.kind == "done" and answering:
            log[-1]["text"] = event.text
            if self.helper is not None and self.helper.full and {"who": "note", "text": HELPER_FULL} not in log:
                log.append({"who": "note", "text": HELPER_FULL})   # offered once a chat
        elif event.kind == "error":
            if answering and not log[-1]["text"]:
                log.pop()
            log.append({"who": "error", "text": event.text})
        if event.kind in ("done", "error"):
            self.helper_reading = ""
        drawer = next((s for s in self.screen_stack if isinstance(s, HelperDrawer)), None)
        if drawer is not None:
            if drawer.is_mounted:   # one pushed but not yet composed paints itself on mounting
                drawer.paint(last_only=event.kind == "text")
        elif event.kind in ("done", "error"):
            self.notify("The helper has answered: Alt+Q" if event.kind == "done" else "The helper couldn't answer: Alt+Q")

    def helper_status(self) -> str:
        """The drawer's status line: what the helper is reading, or that it's thinking."""
        if self.helper is None or not self.helper.busy:
            return ""
        if self.helper_reading:
            return f"Reading {self.helper_reading}"
        return "" if self.helper_log and self.helper_log[-1]["text"] else "Thinking…"

    def new_helper_chat(self) -> None:
        """New chat: the helper's claude stopped and the chat forgotten."""
        if self.helper is not None:
            self.helper.reset()
        self.helper_log, self.helper_reading = [], ""

    def action_help(self) -> None:
        if self.under_dialog():
            return
        shown = [b for b in SDK_BUTTONS if any(showing(x) for x in self.screen.query(f"#{b}"))]
        self.push_screen(KeysHelp(shown + ["handover"] * ("interrupt" in shown)))   # Handover: the menu's, with Interrupt

    def offer_answered(self, answer: str) -> None:
        """The tour's invite answered. Start or Never: it never comes back. Later records
        RESET, so every start offers it again, sessions or not, until Start or Never."""
        if self.told(self.client.answer_offer({"start": True, "never": False}.get(answer))).ok:
            self.begin_tour()
        self.paint_badge()

    def topup_answered(self, answer: str) -> None:
        """An upgrader's invite answered (Q120 C). Start: the top-up. Later: nothing recorded,
        so the badge carries it and the next start offers it again. Never: every pending
        feature skipped (Hub.answer_offer), so only later ones are offered."""
        if answer == "start":
            self.begin_topup()
        elif answer == "never":
            self.told(self.client.answer_offer(False))
        else:
            self.notify("Later: the badge in the title bar, or Alt+T, offers it; so does the next start.")
        self.paint_badge()

    def composing(self):
        """The compose box in use and the item it answers: the thread view's, or the inbox's."""
        self.settle()
        if boxed(self.screen):
            return self.screen.box, (self.screen.sid, self.screen.ref)
        if self.screen is self.screen_stack[0]:
            # following a conversation, the box sends the session a general message
            return self.answer, self.selected
        return None, None   # a dialog is open: its keys are its own

    def typed(self):
        box, target = self.composing()
        if box is None:
            return None, None, None
        text = emoji.convert(box.text.strip())
        if not text or not target:
            self.notify("pick an item and type something first", severity="warning")
            return None, None, None
        return box, target, text

    @session_action
    def action_submit(self, now: bool = False) -> None:
        """Ctrl+Enter: queued or sent at once, by the session's mode. Alt+S (now): sent at
        once whatever the mode, the rest of the queue left queued (#124)."""
        self.settle()
        box, target = self.composing()
        if box is not None and target and self.nudged(target):
            self.compact_now(target)   # the box holds its instructions, if anything
            return
        box, target, text = self.typed()
        if not box:
            return
        quote = self.doc_quotes.get(target)   # Detail's box or a full-screen doc's: a doc's alone has one
        if now and self.dead(target[0]) and not self.asking(target):   # it comes back to take it (#221)
            self.offer_wake(target[0], lambda: self.wake(target[0], box, target, quoted(quote, text)))
            return
        failed = self.submitted(box, target)   # gone from the box at once, back if the daemon refuses it

        def landed(done) -> None:
            if done.denied:   # an explicit act, as Delete is: selected, the item moves at once (ranked)
                self.repin.add(f"{target[0]}|{target[1]}")
            self.to_answer(box)
        # an open permission is denied, never queued (#53); one answered meanwhile isn't ok
        self.send_off(lambda: self.client.submit(target, quoted(quote, text), now), landed, failed)

    def submitted(self, box, target) -> Callable[[], None]:
        """What was typed has gone, shown as it's sent (send_off): the box cleared and its quote
        said. What puts them back, for a send that fails: unless something else was typed since."""
        quote, typed = self.doc_quotes.get(target), box.text
        box.text = ""
        if quote:   # said: the next comment is general, unless another block is clicked
            self.doc_quotes.pop(target, None)
            self.paint_quote()

        def put_back() -> None:
            if box.is_mounted and not box.text:
                box.text = typed
                if quote and target not in self.doc_quotes:
                    self.doc_quotes[target] = quote
                    self.paint_quote()
        return put_back

    def to_answer(self, box) -> None:
        """A full-screen item's thread at its end, where the answer just sent shows."""
        if isinstance(self.screen, ThreadView) and box is self.screen.box:
            self.call_after_refresh(self.screen.query_one("#thread-scroll").scroll_end, animate=False)   # as paint

    @session_action
    def action_recall(self) -> None:
        """Ctrl+R: take this item's latest queued answer back into the box, to edit it or drop
        it. With nothing queued for it and the item list focused, reopen the finished items
        marked, or else the highlighted one if it's finished (close): what Delete closed comes
        back. In a text box it only ever takes back, so typing there never reopens anything."""
        self.settle()
        box, target = self.composing()
        if box is None or not target:
            return
        drafts = [m for m in self.client.drafts(target[0]) if m["item_ref"] == target[1]]
        if not drafts and self.focused is self.items_table:
            marks = set(self.items_table.marked)   # the row and marks as typed on (#312)
            if self.behind_deletes(lambda: self.reopen_later(target, marks), lane=True):   # reopening what a Delete or a command still landing takes
                return
            if self.reopen(target, marks):
                return
        if box.text.strip():
            self.notify("the box isn't empty: queue or clear it first", severity="warning")
            return
        if not drafts:
            self.notify(f"nothing queued for {aimed(target)}")
            return

        def landed(body) -> None:
            """Taken back, on the lane (#391): into the box, or, if something was typed there
            meanwhile, after it, so neither is lost. The box on another item by then (the
            selection moved, the thread closed): kept for this one's, as what's typed is."""
            if not body:
                self.notify(f"nothing queued for {aimed(target)}: it was sent meanwhile")
                return
            if not box.is_mounted or (box is self.answer and self.selected != target):
                kept = self.kept.take(target).rstrip()
                self.kept.keep(target, f"{kept}\n\n{body}" if kept else body)
                self.notify(f"taken back: in {aimed(target)}'s box")
                return
            typed = box.text.rstrip()
            box.text = f"{typed}\n\n{body}" if typed else body
            box.move_cursor(box.document.end)
            self.notify("taken back: submit it again, or clear it to drop it")
        self.send_off(lambda: self.client.unqueue(drafts[-1]["id"]), landed)

    @session_action
    def reopen_later(self, target, marks: set) -> None:
        """Ctrl+R's reopen once the deletes before it have landed (behind_deletes): said if
        there's nothing to reopen by then."""
        if not self.reopen(target, marks):
            self.notify(f"nothing to reopen at {aimed(target)}")

    def reopen(self, target, marks: set) -> bool:
        """Ctrl+R in the item list, with nothing queued: the marked rows' finished items reopened,
        or else the target if it's finished (close). False with nothing of the kind to reopen."""
        if marks:
            self.close_marked(False, marks)
            return True
        item = target[1] and self.client.item(*target)
        if item and closable(item) and standing(item) == "finished":
            def landed(_) -> None:
                self.undoable(f"reopened {item['ref']}", [item])
                self.notify(f"reopened {item['ref']} as {CLOSABLE.get(item['kind'], item['status'])}")
            self.send_off(self.closing(item, False), landed, settled=lambda: self.closed_shown(item, False))   # on the lane (#391)
            return True
        return False

    def bar_session(self, screen) -> str | None:
        """The session in context on a screen, which its keys, buttons, hint and activity line
        all act on or describe: the thread's, else the followed session, highlighted in the
        session list (D20), or with none selected the selected item's (focus_sid). In the
        coordinator's inbox, a flagged item's selected: its own session's, as if followed (#413)."""
        if boxed(screen):
            return screen.sid
        if self.filter_sid and self.selected and self.selected[1] and self.selected[0] != self.filter_sid \
                and any(s["id"] == self.selected[0] for s in self.sessions):   # and still there, as focus_sid asks
            return self.selected[0]
        return self.focus_sid()

    def bar_item(self, screen) -> tuple[str, str] | None:
        """The item in context on a screen: the thread's, else the inbox's selected item."""
        self.settle()
        if boxed(screen):
            return (screen.sid, screen.ref)
        if self.selected and self.selected[1]:
            return self.selected
        return None

    def asking(self, target):
        return self.client.asking(target)

    def context_session(self) -> str | None:
        """The session a key acts on, or None (said so) with no session in context. A dialog
        in front has its own keys."""
        self.settle()
        if self.composing()[0] is None:
            return None
        sid = self.bar_session(self.screen)
        if sid is None:
            self.notify("select a session first", severity="warning")
        return sid

    ctrl_s_hinted = None   # (box, text) the last CTRL_S_HINT was shown for, until CTRL_S_AGAIN has passed

    def action_send_session(self, hint: bool = True) -> None:
        """Ctrl+S: the session's queue sent; one that isn't running is offered Unpark or
        Relaunch first, the queue its first prompt on waking (#221). With text in the focused
        box, first asks whether Ctrl+Enter was meant (#271); hint False, the tour's Send, doesn't."""
        self.settle()
        if sid := self.context_session():
            if hint and self.ctrl_s_meant_enter():
                return
            focused = self.focused
            if self.dead(sid) and self.client.drafts(sid):
                self.offer_wake(sid, lambda: (self.wake(sid), self.after_send(focused)))
                return
            self.send_session(sid)
            self.after_send(focused)

    def ctrl_s_meant_enter(self) -> bool:
        """True, with CTRL_S_HINT shown, when the focused text box holds text and no hint for that
        same box and text is still showing (#271): the next Ctrl+S then sends as ever."""
        box = self.focused
        text = box.text if isinstance(box, TextArea) else box.value if isinstance(box, Input) else ""
        shown, self.ctrl_s_hinted = self.ctrl_s_hinted, None
        if not text.strip() or shown == (box, text):
            return False
        self.ctrl_s_hinted = hinted = (box, text)
        self.notify(CTRL_S_HINT, timeout=CTRL_S_AGAIN)
        self.after(CTRL_S_AGAIN, lambda: self.ctrl_s_hinted is hinted and setattr(self, "ctrl_s_hinted", None))
        return True

    @session_action
    def offer_wake(self, sid: str, then) -> None:
        """Ctrl+S or Alt+S on a session that isn't running: Unpark (a parked one) or Relaunch
        it and send? then, on Yes; on No nothing is sent, and the box keeps its text."""
        s = self.row(sid)
        self.push_screen(Confirm(f"{wake_verb(s)} {self.display_name(s)} and send?"),
                         lambda yes: yes and then())

    @session_action
    def wake(self, sid: str, box=None, target=None, text: str | None = None) -> None:
        """Bring the session back with its queue, and text if given, as its first prompt
        (Hub.wake_and_send): the box cleared at once (submitted), and its text put back if the
        wake fails."""
        put_back = self.submitted(box, target) if box is not None else None

        def failed() -> None:
            if put_back is not None:
                put_back()
        self.pressing(sid, "relaunch", lambda: self.client.wake_and_send(sid, target and target[1], text),
                      landed=lambda _: box is not None and self.to_answer(box), failed=failed)

    @session_action
    def send_session(self, sid: str) -> None:
        self.send_off(lambda: self.client.send_queue(sid))   # a dead one's, as its hidden Send button: its drafts stay drafts (#62)

    @session_action
    def send_all(self) -> None:
        self.send_off(self.client.send_all)

    def action_toggle_mode(self) -> None:
        self.settle()
        if sid := self.context_session():
            self.toggle_mode(sid)

    @session_action
    def toggle_mode(self, sid: str) -> None:
        self.send_off(lambda: self.client.toggle_mode(sid))

    @on(Button.Pressed, "#mode")
    def mode_pressed(self, event: Button.Pressed) -> None:
        self.settle()
        if sid := self.bar_session(event.button.screen):
            self.toggle_mode(sid)

    @on(Button.Pressed, "#send")
    def send_pressed(self, event: Button.Pressed) -> None:
        self.settle()
        if sid := self.bar_session(event.button.screen):
            focused = self.focused
            self.send_session(sid)
            self.after_send(focused)

    @on(Button.Pressed, "#send-all")
    def send_all_pressed(self) -> None:
        self.send_all()

    @on(Button.Pressed, "#allow, #always, #deny")
    def permission_pressed(self, event: Button.Pressed) -> None:
        """Answer a permission item by its buttons: Allow and Always at once; Deny first asks
        for an optional reason (DenyReason), in place of the buttons."""
        self.settle()
        target = self.bar_item(event.button.screen)
        if not target:
            return
        if event.button.id == "deny":
            reason = event.button.screen.query_one(DenyReason)
            reason.target, box = target, reason.query_one(Input)
            box.value = ""
            self.paint_sendbar()
            event.button.screen.set_focus(box)
            return
        self.deny_or_allow(target, event.button.id)

    @on(Input.Submitted, "#deny-reason")
    def deny_submitted(self, event: Input.Submitted) -> None:
        """Enter in Deny's reason: denied, with what's typed (none: a plain deny)."""
        reason = event.input.parent
        target, reason.target = reason.target, None
        if target:
            self.deny_or_allow(target, "deny", emoji.convert(event.value.strip()))
        else:
            self.paint_sendbar()

    def deny_or_allow(self, target: tuple[str, str], decision: str, message: str = "") -> None:
        self.answer_permission(*target, decision, message)   # answered meanwhile, or the session went: said as it lands

    @on(Button.Pressed, "#interrupt, #compact")
    def host_pressed(self, event: Button.Pressed) -> None:
        self.settle()
        sid = self.bar_session(event.button.screen)
        if not sid:
            return
        what = event.button.id
        if what == "interrupt":
            self.host_command(sid, what)
        else:   # Compact, on the session pressed on
            self.first_press(what, lambda: self.compact_asked(sid), sid)

    @session_action
    def compact_asked(self, sid: str) -> None:
        """host_pressed's Compact, on the session it was pressed on (first_press): gone meanwhile,
        said (session_action)."""
        self.push_screen(CompactSession(self.label(sid)), lambda plan: plan and self.host_command(sid, "compact", **plan))

    def handover(self, sid: str) -> None:
        """Handover to Claude Code in a shell, from the session menu (#257): a hosted session
        handed to a Claude Code tab, the hub's shell command, asked first."""
        s = self.row(sid)
        if s is None or not (runner(s) == "sdk" and self.running(sid) and not s["shell"]):
            self.notify(f"{HANDOVER} applies only to a session run in the wheelhouse", severity="warning")
            return
        self.push_screen(Confirm(f"Open {self.label(sid)} in a terminal tab? The wheelhouse hands it over, "
                                 "and takes it back when you /exit the tab."),
                         lambda yes: yes and self.host_command(sid, "shell", press_as="handover"))

    def command_item(self, target, also: tuple[str, ...] = ()):
        """The item in context if it's a command item still to run (#257): open, or failed and so
        run again (#335); not one running (#339), run well or closed; or one of the also statuses.
        Else None."""
        item = target and target[1] and self.client.item(*target)
        return item if item and item["kind"] == "command" and item["status"] in (*RUNNABLE, *also) else None

    @on(Button.Pressed, "#run-command")
    def run_pressed(self, event: Button.Pressed) -> None:
        """Run, on a command item (#257): RunCommand with its text and whether the session asked
        for the output; its answer run in a quick shell's tab (Hub.run_command)."""
        self.settle()
        target = self.bar_item(event.button.screen)
        if not target or self.command_item(target) is None:
            return
        if self.client.elsewhere:
            self.notify("Run opens a tab on the machine the wheelhouse runs on, which isn't this one: "
                        "nothing run", severity="warning")
            return
        found = self.client.thread(*target)
        if found is None:
            return
        item, name = found[0], self.display_name(self.row(target[0]))

        def dialog(where) -> RunCommand:
            cwd, gone = where
            return RunCommand(item["ref"], name, item["title"], cwd or f"{gone} (gone: Run refuses)",
                              item["body"], bool(item["want_output"]))
        # its directory read off the UI thread while its place shows (open_after_read, #391)
        self.open_after_read(f"Run {item['ref']} from {name}", lambda: self.client.shell_dir(target[0]), dialog,
                             lambda answer: answer and self.run_command(target, answer))

    def run_command(self, target: tuple[str, str], answer: dict) -> None:
        """The Run dialog's answer sent. A run the daemon never had says so on its ref and why
        (the daemon replaced, out of reach, or lost mid-request), not a bare link error (#335)."""
        if self.client.replaced:
            self.notify(f"{target[1]} wasn't run: {self.client.replaced}", severity="error")
            return
        def run() -> Done:
            done = self.client.run_command(*target, answer["text"], answer["send"], answer["now"])
            if not done.ok:
                done.notices = [dataclasses.replace(n, text=f"{target[1]} {'may not have run' if n.text == LOST else 'was not run'}: "
                                                    f"{n.text}") if n.severity == "error" else n for n in done.notices]
            return done
        # in process, the hub's own check (the dialog's ran first) raises ValueError: said as it lands
        self.send_off(run)

    @on(Button.Pressed, "#shell")
    def shell_pressed(self, event: Button.Pressed) -> None:
        self.settle()
        self.quick_shell(self.bar_session(event.button.screen))

    def quick_shell(self, sid: str | None) -> None:
        """Shell (#257): a quick shell's tab in the session's directory, or home with none. Not
        an operation on the session: allowed whatever it is doing. With --connect the tab would
        open on the other machine, out of sight, so it says so and opens nothing."""
        if self.client.elsewhere:
            self.notify("Shell opens a tab on the machine the wheelhouse runs on, which isn't this one: "
                        "nothing opened", severity="warning")
            return
        self.told(self.client.open_shell(sid))

    def host_command(self, sid: str, what: str, notes: str | None = None, then: str | None = None,
                     press_as: str | None = None) -> None:
        self.pressing(sid, press_as or what, lambda: self.client.host_command(sid, what, notes, then))

    @on(Button.Pressed, "#compact-now, #leave-it")
    def compact_question_pressed(self, event: Button.Pressed) -> None:
        """The question suggesting Compact: Compact, with what's typed in the box below as its
        instructions (compact_now), or Leave it, which closes it."""
        self.settle()
        target = self.bar_item(event.button.screen)
        if not target or not self.nudged(target):
            return
        if event.button.id == "leave-it":
            self.send_off(lambda: self.client.close(*target, True))
        else:   # on the item pressed on
            self.first_press("compact-now", lambda: self.compact_now(target), target)

    @on(Button.Pressed, "#keep-waiting, #abort-compaction")
    def notes_wait_pressed(self, event: Button.Pressed) -> None:
        """The question whether to wait for a compaction's notes (#244): Keep waiting, or Abort."""
        self.settle()
        target = self.bar_item(event.button.screen)
        if target and self.notes_waiting(target):
            abort = event.button.id == "abort-compaction"
            self.send_off(lambda: self.client.notes_wait(*target, abort))

    def notes_waiting(self, target) -> bool:
        """Whether the item in context is the host's open question whether to wait for a
        compaction's notes (NOTES_WAIT)."""
        return self.client.notes_question(target) is not None

    def nudged(self, target) -> bool:
        """Whether the item in context is the question suggesting Compact, of a session whose
        host is running: the conversation's own Compact button shows only then too."""
        if self.client.compact_question(target) is None:
            return False
        s = next((x for x in self.sessions if x["id"] == target[0]), None)
        return s is not None and runner(s) == "sdk" and self.running(s["id"]) and not s["shell"]

    def compact_now(self, target: tuple[str, str]) -> None:
        """Compact from its question: the box's text, if any, the instructions, and the
        question's choice what follows. The question closes itself once compacted (host.nudge)."""
        box, aimed_at = self.composing()
        notes = emoji.convert(box.text.strip()) if box is not None and aimed_at == target else ""
        rows = self.bar_widgets(self.screen)[3]
        then = rows[0].then if rows else DEFAULT_THEN
        if notes:   # taken as the instructions, put back if the command fails
            box.text = ""

        def failed() -> None:
            self.pressed.pop((target[0], "compact-now"), None)
            if notes and not box.text:
                box.text = notes
        # off until the question closes (follow_presses)
        self.press(target[0], "compact-now", target[1])
        self.paint_sendbar()
        self.send_off(lambda: self.client.host_command(target[0], "compact", notes or None, then), failed=failed)

    @on(Button.Pressed, "#model")
    @session_action
    def model_pressed(self) -> None:
        """Model, on the current session: a list of the models, warning that the cache goes."""
        self.settle()
        sid = self.current_session()
        if sid:
            s = self.row(sid)
            current = models.field(s, "model") or models.field(s, "applied_model")
            self.push_screen(ChooseModel(display_name(s), current, self.client.model_choices()), lambda model: self.change_model(sid, model))

    @session_action
    def change_model(self, sid: str, model: str | None) -> None:
        if model:   # not if cancelled
            self.pressing(sid, "model", lambda: self.client.set_model(sid, model))

    @on(Splitter.Resized)
    def keep_layout(self, event: Splitter.Resized) -> None:
        """A splitter dragged: its size is kept for next time. Reset: the default again."""
        self.client.set_setting(LAYOUT + event.splitter.key, None if event.fraction is None else f"{event.fraction:.6f}")
        self.fit_layout()   # the default put back may not fit

    # the session area: the list's highlighted session, and its buttons

    def current_session(self) -> str | None:
        """The current session: the one highlighted in the session list (D20). None with
        none selected, the highlight hidden (clear_filter)."""
        table = self.session_list
        if not table.show_cursor or not table.row_count or table.blank(table.cursor_row):   # blank: as a rebuild lands
            return None
        return table.coordinate_to_cell_key((table.cursor_row, 0)).row_key.value

    def action_new_session(self) -> None:
        if self.under_dialog():
            return
        self.new_session()

    def new_session(self) -> None:
        """New session opened: for the tour's demo, filled in (Alt+N, or the tour's button)."""
        stop = self.tour.stop if self.tour is not None and self.tour.kind == TOUR else None
        demo = stop is not None and stop.id == "create"   # the tour's demo: filled in (Q119)
        self.push_screen(NewSession(tutorial.form(self.client.tutorial_dir), whatsnew.LAUNCH) if demo
                         else self.spare(NewSession), self.launch_new)

    def launch_new(self, form) -> None:
        """New session's launch: selected in the session list as its row appears (#116;
        paint_sessions), as the tour's demo is (Doug, #101 5), so its buttons and inbox are at hand."""
        if form:
            was = self.selected
            self.send_off(lambda: self.client.new_session(**form),
                          lambda done: done.sid and self.select_on_show(done.sid, was))

    def select_on_show(self, sid: str, was: tuple | None) -> None:
        """Select sid once its row shows (paint_sessions), unless the selection has moved from was."""
        self.select_new, self.select_from = sid, was
        self.refresh_data()

    def action_adopt(self) -> None:
        if self.under_dialog():
            return
        self.open_after_read("ADOPT A SESSION", self.client.adoptable, AdoptSession, self.launch_adopted)

    def launch_adopted(self, form) -> None:
        if form:
            self.send_off(lambda: self.client.adopt(form["candidate"], form["name"]))

    async def action_press(self, button_id: str) -> None:
        """A key standing in for a button: as a click on it, on the
        screen in front, the inbox or a full-screen item, from a text box too (each has a modifier,
        #189). Not under a dialog, whose keys are its own. One that doesn't apply to what's
        in context says so rather than doing nothing."""
        if self.composing()[0] is None:
            return
        if button_id == "shell":   # from anywhere, with a session in context or none (#257)
            self.settle()
            self.quick_shell(self.bar_session(self.screen))
            return
        inbox = self.screen is self.screen_stack[0]
        if inbox and button_id in dict(LIFECYCLE).values() and self.current_session() is None:
            return   # none selected: its buttons are disabled, and their keys do nothing (D20)
        sid = self.current_session() if button_id == "park" else None
        if sid and self.state(self.row(sid)) == "parked":   # P presses Unpark, the Relaunch button there
            button_id = "relaunch"
        if button_id in WAIT_KEYS and any(showing(b) for b in self.screen.query("#keep-waiting")):
            button_id = WAIT_KEYS[button_id]   # on the question whether to wait for a compaction's notes
        elif button_id in NUDGE_KEYS and any(showing(r) for r in self.screen.query(CompactButtons)):
            button_id = NUDGE_KEYS[button_id]   # 1 to 3 on the question suggesting Compact: its own
        button = next(iter(self.screen.query(f"#{button_id}")), None)
        if button is None:   # not on this screen (Model, in a full-screen item's bar): said all the same
            name = next((b.description for b in BUTTON_KEYS if b.action == f"press('{button_id}')"),
                        button_id.capitalize())
            where = ": it's with the session list's buttons" if button_id in dict(LIFECYCLE).values() else ""
            self.notify(f"{name} doesn't apply here{where}", severity="warning")
            return
        if not showing(button):
            whose = "the item in context" if button_id in ("allow", "always", "deny") else "this session"
            self.notify(f"{button.label} doesn't apply to {whose}", severity="warning")
        elif button.disabled:
            self.notify(f"{button.label}: nothing to do", severity="warning")
        elif button.has_class("busy"):
            button.say_busy()   # as a click on it says (BusyButton)
        elif isinstance(button, RadioButton):
            button.value = True   # a then-choice: pressed in its set
        else:
            # handled now, as the key arrived (take_key): press() posts it to the button, from
            # where it reaches the app behind the keys typed after it, an arrow moving what it acts on
            button._start_active_affect()
            await self._dispatch_message(Button.Pressed(button))

    async def land(self, commands: bool = True) -> None:
        """What the keys before this one set in motion, landed before it acts (take_key), as if
        they had been typed slowly: a screen one opened has mounted and taken its focus; what
        was sent to the focus has been handled, and so has each message that bubbles from there
        to its screen, as a button's Pressed, an input's Submitted or a row's Selected; and a
        dialog that closed has given its answer to whatever opened it, which Textual runs once
        the app's current message (this key) is done. A message that reaches the app itself
        waits behind the burst, so what it would do is done here or at once instead: a key that
        presses a button or selects a row acts as it arrives (action_press, select_now), a
        click's selection runs here, as the app's next callback (SessionList), and last, the
        lists' cursors the keys moved are settled (settle), their highlights being such
        messages. A command a key sent (send_off) lands too, unless this key only types into a
        text box (commands False): its acknowledgement painted at once, the key behind it
        acts on what it did (#385). It waits only when something is waiting, and the refresh tick waits for it
        (tick), so a burst ends the same wherever a tick falls. Bounded: a widget kept busy, or
        a screen slow to mount, never holds the app up for long, though long enough for the
        inbox to restyle as the screen over it closes (a fifth of a second, under load)."""
        deadline = time.monotonic() + 2
        self.landing = True
        try:
            while time.monotonic() < deadline:
                if self._next_callbacks:
                    await self._flush_next_callbacks()
                    continue
                # the commands sent on the lane (send_off), and the writes waiting for them or a Delete
                # (behind_deletes), landed as if typed slowly: a key after a waiting Ctrl+Z reads what it undid
                if commands and (self.holding or self.behind):
                    await asyncio.sleep(LANE_POLL)
                    continue
                if not self.screen_stack:   # shutting down: nothing to act on
                    return
                if not self.screen.is_mounted:   # it takes its focus as it mounts
                    await asyncio.wait_for(self.screen._mounted_event.wait(), deadline - time.monotonic())
                    continue
                chain = [w for w in (self.focused or self.screen).ancestors_with_self if w is not self]
                # the focus first, as messages bubble. A message its pump has taken from the queue
                # to look at while it handles the one before isn't in the queue's size
                waiting = next((w for w in chain if w.message_queue_size or w._pending_message is not None), None)
                if waiting is None:
                    break
                landed = asyncio.get_running_loop().create_future()
                # a callback queued behind them runs once they have
                if not waiting.call_later(lambda: landed.done() or landed.set_result(None)):
                    break   # closing: nothing more of it lands
                await asyncio.wait_for(landed, deadline - time.monotonic())
        except asyncio.TimeoutError:
            pass
        finally:
            self.landing = False
        self.settle()   # the cursors those keys moved, followed and selected as if typed slowly

    def action_focus_next(self) -> None:
        self.cycle_focus(1)

    def action_focus_previous(self) -> None:
        self.cycle_focus(-1)

    def cycle_focus(self, step: int) -> None:
        """Tab and Shift+Tab on the inbox and a full-screen item go round tab_stops (#77);
        elsewhere (a doc, a dialog) in screen order. In an answer box with an emoji code being
        typed, Tab takes the suggestion chosen instead. Tab is a key, so the cursors have
        settled (land) before it moves on."""
        if step > 0 and isinstance(self.focused, Compose) and self.focused.take_suggestion():
            return
        screen = self.screen
        chain = tab_stops(screen) if self.stopped(screen) else [(w, None) for w in screen.focus_chain]
        if not chain:
            return
        at = stop_of(self.focused)
        here = chain.index(at) if at in chain else (-1 if step > 0 else 0)
        nxt, part = chain[(here + step) % len(chain)]
        if part is not None:   # a stop inside a pane (tab_parts)
            nxt.focus_part(part)
        # at once, not after a refresh as focus() does: keys behind it go there. A conversation
        # or thread stays where it's scrolled to, not taken to its top as Textual would (D43)
        screen.set_focus(nxt, scroll_visible=not isinstance(nxt, Transcript))

    def row(self, sid: str):
        return self.client.row(sid)

    def label(self, sid: str) -> str:
        s = self.row(sid)
        return f"{s['name'] or os.path.basename(s['cwd'])} ({short(sid)}, {s['cwd']})"

    def stopped(self, screen: Screen) -> bool:
        """Whether Tab goes round tab_stops there: the inbox and a full-screen item (#77)."""
        return screen is self.screen_stack[0] or boxed(screen)

    def focus_answer(self) -> bool:
        """Focus to the answer box on the screen in front (or Deny's reason in its place), if
        one shows: a click in the conversation, and Send (#77)."""
        box = next((w for w, _ in tab_stops(self.screen) if w.id in ANSWER_BOXES), None)
        if box is not None:
            self.screen.set_focus(box, scroll_visible=False)
        return box is not None

    def mark_panel(self, widget: Widget) -> None:
        """The pane holding focus gets `-focus-within`, its border lit: restyling the pane
        alone, where `:focus-within` restyles every widget in it at each focus move, which a
        busy machine feels as lag (#366). Read from where focus is now, so a blur and a focus
        arriving in either order agree, and a pane lit for a widget since removed (no blur
        reaches it) goes dark at the next move. Removing the last focusable widget leaves the
        pane lit until then: Textual's blur reaches it detached, with no ancestor to tell.
        Only the panes are restyled, so a `-focus-within` rule may set their own border and
        the like, not inherited properties or descendants' styles."""
        panels = {w for w in widget.ancestors_with_self if isinstance(w, Widget) and w.has_class("panel")}
        if widget.is_attached:
            panels.update(widget.screen.query(".panel.-focus-within"))
        changed = [p for p in panels if p.has_class("-focus-within") != p.has_focus_within]
        for panel in changed:
            panel.set_class(not panel.has_class("-focus-within"), "-focus-within", update=False)
        if changed:
            self.stylesheet.update_nodes(changed, animate=True)

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        self.mark_panel(event.widget)

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        """A focused button disabled or hidden (Send, once its queue has gone) loses focus to
        the answer box, or with none showing to the next Tab stop: not to a sibling, or to
        nothing, as Textual would (#77). Not when its going put focus somewhere itself (Deny,
        in its reason)."""
        self.mark_panel(event.widget)
        if not self.screen_stack:   # the app closing: no screen left to put focus on
            return
        lost, screen = event.widget, self.screen
        if not isinstance(lost, BarButton) or not lost.is_attached or lost.screen is not screen \
                or not self.stopped(screen) or not (screen.focused is None or isinstance(screen.focused, Button)):
            return
        stops = [w for w, _ in tab_stops(screen)]
        if lost in stops or self.focus_answer() or not stops:
            return
        screen.set_focus(next((b for b in stops if isinstance(b, BarButton) and reading_order(b) > reading_order(lost)),
                              stops[0]))

    def after_send(self, focused: Widget | None) -> None:
        """Send, by its button or Ctrl+S, from the answer box or a button: focus to the answer
        box, not lost with Send, disabled now its queue has gone. From a list it stays (#77)."""
        if isinstance(focused, Button) or getattr(focused, "id", None) in ANSWER_BOXES:
            self.focus_answer()

    def action_mcp_servers(self) -> None:
        """MCP servers (Alt+Shift+M): the session in context's, asking its host to look again."""
        if self.under_dialog():
            return
        if sid := self.context_session():
            try:
                s = self.row(sid)
            except SessionGone:
                return
            if runner(s) == "sdk" and not s["shell"] and self.client.running(sid):
                self.client.mcp(sid, "check")
            self.push_screen(McpServers(sid))

    def action_relaunch_all(self) -> None:
        """Relaunch all: every Available session, and every running one on older code (⟳,
        #378: stopped and started again, not compacted first, a mid-turn one as its turn ends),
        once confirmed. Parked and
        other Active ones are left alone."""
        if self.under_dialog():
            return
        sids = self.client.relaunchable()
        if not sids:
            self.notify("nothing to relaunch: no session is Available or on older code")
            return
        running = [sid for sid in sids if self.running(sid)]
        # mid-turn is the hub's to judge (Hub.in_turn, from the transcript), as each relaunch comes due
        what = ", ".join(part for part in (
            f"{len(sids) - len(running)} Available" if len(running) < len(sids) else "",
            f"{len(running)} running on older code, stopped and started again without compacting first, "
            "so each loads its whole context again; a mid-turn one waits for its turn to end" if running else "")
            if part)
        self.push_screen(Confirm(f"Relaunch {len(sids)} session(s)? {what}."),
                         lambda yes: yes and self.send_off(lambda: self.client.relaunch_all(sids)))

    @on(Button.Pressed, "#park")
    @session_action
    def park_pressed(self) -> None:
        """Park: an Active session is asked (it writes its handoff notes, then stops); an
        Available one is parked at once. A Parked one's Alt+P is Unpark (action_press)."""
        self.settle()
        sid = self.current_session()
        if not sid:
            return
        s = self.row(sid)
        if self.state(s) == "parked":
            self.relaunch_pressed()
        elif s["parked"]:   # parked under the old rules and still running: only the flag goes
            self.follow(sid)
            self.send_off(lambda: self.client.unpark(sid))
        elif self.client.sdk and runner(s) == "sdk" and not s["shell"] and self.running(sid) and self.pending(sid) is None:
            # a host's session in SDK mode: it may be compacted once parked, offered while its cache is warm
            self.push_screen(ParkSession(self.label(sid), self.client.warm(sid)),
                             lambda form: form and self.ask(sid, "park", form["compact"]))
        else:
            self.lifecycle(sid, "park", f"Park {self.label(sid)}?")

    @on(Button.Pressed, "#rename")
    @session_action
    def rename_pressed(self) -> None:
        self.settle()
        sid = self.current_session()
        if sid:
            self.push_screen(RenameSession(self.row(sid)["name"]), lambda name: self.rename(sid, name))

    @session_action
    def rename(self, sid: str, name: str | None) -> None:
        if name is not None:   # not if cancelled
            self.send_off(lambda: self.client.rename(sid, name))

    def show_session_info(self, sid: str) -> None:
        """A session's status info (SessionInfo), as the stats pane's (i) asks (#242), read off
        the UI thread while its place shows (open_after_read, #391)."""
        def failed(e: Exception) -> None:
            if not isinstance(e, SessionGone):   # the daemon unreachable or refusing
                self.notify(f"can't show the session info: {e}", severity="error")
        self.open_after_read("SESSION INFO", lambda: self.client.session_info(sid), SessionInfo, failed=failed)

    @on(Button.Pressed, "#fork")
    @session_action
    def fork_pressed(self) -> None:
        """Fork: the dialog (ForkSession), then the fork, which the list follows."""
        self.settle()
        sid = self.current_session()
        if not sid:
            return
        self.open_after_read("FORK", lambda: self.client.fork_plan(sid), ForkSession,
                             lambda form: form and self.fork(sid, form),
                             lambda e: self.notify(f"can't fork: {e}", severity="error"))

    @session_action
    def fork(self, sid: str, form: dict) -> None:
        at, was = Press.now(), self.fork_from.get(sid)
        self.forking.setdefault(sid, []).append(at)   # until the hub's word of it, made or failed (heard)
        self.fork_from[sid] = self.selected

        def failed() -> None:
            if at in (times := self.forking.get(sid, [])):
                times.remove(at)
            if was is None:
                self.fork_from.pop(sid, None)
            else:
                self.fork_from[sid] = was
        self.pressing(sid, "fork", lambda: self.client.fork(sid, form["refs"], form["branch"]), failed=failed)

    @on(Button.Pressed, "#end")
    @session_action
    def end_pressed(self) -> None:
        """Forget. Stop & Forget on an Active session not yet asked offers ForgetChoice: let
        it know (it does its end steps) or just stop it, by its cache's warmth. The
        first-press dialog first, until answered (first_press)."""
        self.settle()
        sid = self.current_session()
        if sid:
            self.first_press("end", lambda: self.end_now(sid), sid)

    @session_action
    def end_now(self, sid: str) -> None:
        """end_pressed's Forget, on the session it was pressed on (first_press)."""
        n = len(self.client.drafts(sid))
        if self.running(sid) and self.pending(sid) is None:
            warm = self.client.warm(sid)
            prompt = forget_prompt(self.label(sid), warm, self.client.cache_expires(sid),
                                   self.client.context_tokens(sid), n)
            self.push_screen(ForgetChoice(prompt, warm), lambda choice: choice and self.forget(sid, choice))
        else:
            self.lifecycle(sid, "end", self.forget_act(sid, n))

    def forget_act(self, sid: str, n: int) -> str:
        """Forget's confirm, with the queued answers it discards."""
        lost = f" {n} queued answer(s) will be discarded." if n else ""
        return f"Forget {self.label(sid)}? Its wheelhouse data is deleted.{lost}"

    @session_action
    def forget(self, sid: str, choice: str) -> None:
        """ForgetChoice's answer: the end request, or stopped and forgotten now (force). The
        dialog may have sat open while the session stopped or was asked: lifecycle again."""
        if not self.running(sid) or self.pending(sid) is not None:
            self.lifecycle(sid, "end", self.forget_act(sid, len(self.client.drafts(sid))))
        elif choice == "tell":
            self.ask(sid, "end")
        else:
            self.force(sid, "end")

    def lifecycle(self, sid: str, what: str, act: str) -> None:
        """Park or Forget, as hub.VERBS says for the session's state. A running session is
        asked (Forget's choice is ForgetChoice's, before this); one asked already is pressed
        again to cancel or force. One not running is acted on at once, confirmed first where
        VERBS says (act)."""
        if not self.running(sid):
            confirm = VERBS[(self.state(self.row(sid)), what)][1]
            if confirm:
                self.push_screen(Confirm(act), lambda yes: yes and self.act_on_dead(sid, what))
            else:
                self.act_on_dead(sid, what)
            return
        pending = self.pending(sid)
        verb = VERBS[("active", what)][0]
        if pending is None:
            self.ask(sid, what)
        elif pending != what:
            self.notify(f"the session has already been asked to {VERBS[('active', pending)][0].lower()}: "
                        "cancel that first", severity="warning")
        else:
            self.push_screen(Choice(f"{self.label(sid)} has been asked to {verb.lower()} and hasn't yet. "
                                    "Cancel the request?"),
                             lambda choice: self.resolve_request(sid, what, choice))

    @session_action
    def ask(self, sid: str, what: str, compact: bool = False) -> None:
        # Park or Forget, off while asked: pressed again past BUSY_FOR, Cancel
        self.keep_current(sid, what)
        self.pressing(sid, what, lambda: self.client.ask(sid, what, compact))

    @session_action
    def act_on_dead(self, sid: str, what: str) -> None:
        """The confirm may have sat open while the session came back: the hub checks again."""
        self.send_off(lambda: self.client.act_on_dead(sid, what), lambda _: self.keep_current(sid, what))

    @session_action
    def resolve_request(self, sid: str, what: str, choice: str) -> None:
        if choice == "cancel":
            self.send_off(lambda: self.client.cancel_request(sid, what))

    @session_action
    def force(self, sid: str, what: str) -> None:
        self.keep_current(sid, what)
        self.send_off(lambda: self.client.force(sid, what))

    def keep_current(self, sid: str, what: str) -> None:
        """Parking takes a session's items off the unfiltered inbox: following it keeps it
        current, its pinned conversation row selected, so Unpark is one press away."""
        if what == "park":
            self.follow(sid)

