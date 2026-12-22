"""The TUI's way to the hub (.plan/remote.md, phase 2c): one interface, two ways through it.

LocalClient is the hub in process, as the TUI had it before 2c (`--local`): it reads the
store where the TUI did. RemoteClient goes through the daemon, over HTTP and SSE, with its
token. Both answer the same calls with the same values: the sessions' rows and what the
hub works out beside them, the inbox's rows and sets, an item's thread, a conversation;
and the person's commands, each answering what it did (hub.Done), or raising what the hub
raises (SessionGone, KeyError for an item gone or a permission decided already).

What a RemoteClient shows changes only where the hub in process used to read the store:
at refresh(), which the TUI calls at its tick (held off while a key lands) and right after
the person's own command. The daemon's events, and what they make it fetch, wait beside
what's shown until then, so nothing moves a row under a key: a burst of keys ends as the
same keys typed slowly do. A command blocks until it's answered, as the hub's call did,
and the refresh after it fetches what it changed at once."""

import contextlib
import functools
import os
import socket
import threading
import time
import uuid
from typing import Callable, NamedTuple
from urllib.parse import quote

from . import adopt, api, auth, docroots, features, fingerprint, fork, models, plan_usage, served, transcript_usage, tutorial
from .hub import RUNNING, Done, Event, Hub, host_context, requested
from .store import NOTES_SEEN, TOUR_AT, SessionGone, inbox_rank, is_coordinator, standing

TIMEOUT = 10        # seconds a request may take to be answered (a launch, Relaunch all)
# a module's route (call_module): longer than the daemon waits on one (daemon.MODULE_WAIT, 10 s), so its 504 is heard
MODULE_TIMEOUT = 15
CONNECT = 2         # seconds to connect: the daemon is on this machine, or one hop away
STREAM_READ = 40    # seconds the stream may go quiet: the daemon pings every 15
BACKOFF = (0.5, 1, 2, 5)   # seconds between tries to reconnect, the last repeated
AGENT_POLL = 1.0    # a subagent's conversation shown: fetched again each second, as no event says it grew
USAGE_POLL = 60     # the account's usage, as the hub fetches it
ROOTS_EVERY = 5.0   # seconds a --local app keeps the modules' doc roots before asking again (read_doc)
UNREACHABLE = "not connected to the daemon: nothing was sent"
REFUSED = "its token isn't this daemon's: claude-wheelhouse token, on its machine, prints it"
# the daemon replaced under the app (#335): one on other code, or one refusing the app's token
REPLACED = "the daemon was updated: quit and restart the app"
REPLACED_TOKEN = "the daemon was restarted with another token: quit and restart the app"
LOST = "lost the daemon mid-command: it may or may not have been done, so check before trying again"


class Inbox(NamedTuple):
    """What the item list is painted from: the items (the store's rows, ranked as it ranks
    them), and by (session, ref) what's processing, what's queued (ref None for a general
    message) and what's awaiting a reply."""
    items: list
    processing: set
    queued: set
    awaiting: set


class LocalClient(Hub):
    """The hub in process (--local): the TUI's own, reading the store as it always has."""
    remote = False
    elsewhere = False   # the sessions are on this machine
    connected = True
    replaced = None   # no daemon to be replaced under it
    inbox_version = None   # the store has no stamp: the app reads and compares (RemoteClient.inbox_version)

    def land(self) -> None:
        pass   # in process, every read is the store's own: nothing waits to be shown

    def fetch_now(self) -> None:
        pass   # ... and nothing to fetch

    def deferred(self):
        return contextlib.nullcontext()   # a command's write is the store's, read by the next read

    def expect(self, sid: str, ref: str, **fields) -> None:
        return None   # in process a command runs at once (WheelhouseApp.send_off): nothing to show ahead of it

    def expected(self, token) -> None:
        pass

    def expect_session(self, sid: str, **fields) -> None:
        return None   # as expect

    def expected_session(self, token) -> None:
        pass

    def sessions_loaded(self) -> bool:
        return True   # read from the store at every refresh

    def has_conversation(self, sid: str) -> bool:
        return True   # in process, a conversation is read where it's asked for

    def background(self) -> None:
        """The hub's reading at each tick: context sizes, the tab sessions' keepalive, the
        sessions' context notices, the coordinator's digest and permission prompts, subagents, the
        account's usage."""
        self.read_contexts()
        self.keep_warm()
        self.digest_coordinator()
        self.tell_permissions()
        self.tell_context()
        self.watch_agents()
        self.fetch_usage()

    def disconnect(self) -> None:
        """The app is closing: the Claude Code answering /usage goes with it, and any fork
        not yet taken in (Hub.drop_pending_forks)."""
        self.stop_usage()
        self.drop_pending_forks()

    def status(self, sid: str) -> str | None:
        return self.statuses.get(sid)

    def context_size(self, s) -> int | None:
        follower = self.contexts.get(s["id"])
        if not (follower and follower.ready):
            return None
        return transcript_usage.current(follower.snap, host_context(s)).context or None

    def session(self, sid: str):
        return self.store.session(sid)

    def inbox(self, sid: str | None) -> Inbox:
        """Every unparked session's items, or one session's; the coordinator's with the items
        it has flagged from the others (#413, Store.flagged)."""
        processing = self.store.processing()
        queued = {(m["session_id"], m["item_ref"]) for m in self.store.drafts()}
        items = self.store.items(sid)
        if sid and is_coordinator(self.store.session(sid)):
            items = sorted(items + self.store.flagged(sid), key=lambda r: inbox_rank(r, processing))
        return Inbox(items, processing, queued, self.store.awaiting())
    def item(self, sid: str, ref: str):
        return self.store.item(sid, ref)

    def drafts(self, sid: str | None = None) -> list:
        return self.store.drafts(sid)

    def thread(self, sid: str, ref: str):
        """An item and its messages, oldest first, or None if it has gone."""
        item = self.store.item(sid, ref)
        return None if item is None else (item, self.store.thread(sid, ref))

    def setting(self, key: str) -> str | None:
        return self.store.setting(key)

    def set_setting(self, key: str, value: str | None) -> None:
        if value is None:
            self.store.clear_setting(key)
        else:
            self.store.set_setting(key, value)

    def tutorial(self) -> dict | None:
        """What the tour waits on that the store records of the demo session, None while there's
        none (tutorial.facts)."""
        return tutorial.facts(self.store)

    @property
    def tutorial_dir(self) -> str:
        return str(tutorial.tutorial_dir(self.store))

    def should_offer(self) -> bool:
        return tutorial.should_offer(self.store)

    def see_features(self, ids: list[str], notes: str | None = None) -> None:
        """Features the tour has shown (store.see_features), and with them the version whose
        release notes it showed (notes)."""
        self.store.see_features(ids)
        if notes:
            self.store.set_setting(NOTES_SEEN, notes)

    def tour_state(self) -> dict:
        """What the tour's offer is decided from (tutorial.state, tour.opening)."""
        return tutorial.state(self.store)

    def tour_at(self, at: str | None) -> None:
        """Where the tour under way resumes (tour.Tour.where), kept so a pause, or the app
        quitting mid-tour, never loses it; None once it's over."""
        self.set_setting(TOUR_AT, at)

    def start(self, post=None) -> None:
        pass   # its work runs on the app's own workers (spawn, post)

    @functools.cached_property
    def served(self):
        """The modules' daemon side, in process (served.py): made when first asked for."""
        return served.serve(self)

    def call_module(self, mid: str, path: str, body: dict | None = None):
        """A module's own route (api.Context.call), as the daemon would answer it."""
        return self.served.call(mid, path, body)

    def read_doc(self, path: str) -> dict:
        """A doc under a module's doc root, as the daemon's /docs reads it; {"refused": why}
        for a path outside them. Asked at each paint, on the app's thread: the roots are
        asked of the modules again only every ROOTS_EVERY seconds, and the file read again
        only when its stamp has changed, as a remote client's is."""
        now = time.monotonic()
        roots = getattr(self, "doc_roots_at", None)
        if roots is None or now - roots[0] >= ROOTS_EVERY:
            self.doc_roots_at = roots = (now, self.served.doc_roots())
        kept = getattr(self, "docs_read", {}).get(path)
        try:
            doc = docroots.read(path, roots[1], kept and kept.get("stamp"), sorted(self.granted))
        except docroots.Outside as e:
            doc = {"refused": str(e)}
        if doc.get("same"):
            return kept
        self.docs_read = {path: doc}   # the one shown
        return doc

    def write_doc(self, path: str, text: str, mtime_ns: int | None, force: bool = False) -> dict:
        """The doc editor's save, as the daemon's /docs/write makes it (docroots.save): to a doc
        item's file or under a module's doc root, refused if the file changed or went since
        mtime_ns, unless force."""
        return docroots.save(path, text, mtime_ns, self.served.doc_roots(), self.doc_files(), force)


ASIDE_WAIT = 3   # seconds disconnect waits for the writes still to send (aside)


class Unreachable(RuntimeError):
    """The daemon can't be reached: nothing was sent (UNREACHABLE)."""


class Refused(RuntimeError):
    """The daemon refused a request: its status and what it said."""

    def __init__(self, status: int, error: str, kind: str = "", data: dict | None = None):
        super().__init__(error)
        self.status, self.error, self.kind, self.data = status, error, kind, data or {}


def blocks(data) -> list[tuple[str, str]] | None:
    """A conversation as the hub makes it, (who, markdown) pairs, from the daemon's JSON."""
    return None if data is None else [(b["who"], b["text"]) for b in data]


# a daemon on code from before T114, which has no /order routes
OLD_DAEMON_ORDER = ("the wheelhouse daemon runs older code that can't save this order: stop it (claude-wheelhouse "
                    "daemon --stop) and start the wheelhouse again to run it on this code")
TAB_MODE_DAEMON = ("the running daemon is in tab mode: claude-wheelhouse daemon --stop, then start again "
                   "to use SDK mode")
# a daemon already running keeps the usage mode it was started with (features.usage_mode)
USAGE_MODE_DAEMON = ("the running daemon reads plan usage in {mode} mode, not {chosen}: claude-wheelhouse "
                     "daemon --stop, then start again")


class RemoteClient:
    """The daemon's hub, through its routes (daemon.py), with its token. What the TUI shows
    is what refresh() last swapped in; the stream's events and what they fetch wait beside
    it (waiting) until then.

    synchronous: no stream and no threads of its own; each refresh fetches everything at
    once, after before_fetch (a test's: the daemon's tick), as the hub in process read the
    store. revive: called when the daemon can't be reached or refuses the token, to start the
    local one again if it has gone and read its token file again; (its URL, the token or None
    if it can't be read), or None. why_refused: what to say when the daemon refuses the token,
    if not REFUSED (the local daemon's, naming it). elsewhere: the daemon is another
    machine's (--connect)."""
    remote = True
    elsewhere = False
    store = None   # the database is the daemon's

    def __init__(self, url: str, token: str, revive: Callable[[], tuple[str, str | None] | None] | None = None,
                 synchronous: bool = False, why_refused: Callable[[], str] | None = None,
                 before_fetch: Callable[[], None] | None = None, transport=None):
        import httpx2   # here, not at the top: the TUI in process (--local) never loads it
        self.httpx = httpx2
        self.url, self.token, self.revive, self.why_refused = url, token, revive, why_refused
        self.synchronous, self.before_fetch = synchronous, before_fetch
        self.transport = transport
        self.http = self.make_http(TIMEOUT)
        self.usage = plan_usage.AccountUsage()   # the stats pane's: its numbers come from the daemon's
        self.listeners: list[Callable[[Event], None]] = []
        self.post: Callable[[Callable[[], None]], None] = lambda callback: callback()
        self.connected = True
        # what the TUI paints from, as of the last refresh
        self.views: list[dict] = []
        self.by_id: dict[str, dict] = {}
        self.statuses: dict[str, str] = {}
        self.relaunching: set[str] = set()
        self.compacting: set[str] = set()   # those of them compacting first, to relaunch once compacted
        self.items: list[dict] = []
        self.by_key: dict[tuple, dict] = {}
        self.sets = Inbox([], set(), set(), set())
        self.draft_rows: list[dict] = []
        self.tutorial_state: dict = {}
        self.sdk = False   # SDK mode (features.py), the daemon's: off until its inbox says
        self.sdk_said = False   # whether TAB_MODE_DAEMON has been said
        self.usage_mode_said = False   # whether USAGE_MODE_DAEMON has been said
        # the usage mode this app chose (flag or .env), read once, now, while stderr is still
        # the terminal's: a bad .env value is said there, not under the TUI
        self.usage_chosen = features.usage_mode_given()
        # the threads, conversations and subagents' conversations shown, by key: ("thread",
        # sid, ref), ("conversation", sid), ("agent", sid, ref), ("doc", sid, ref), ("file", path)
        self.cache: dict[tuple, object] = {}
        self.shown_seq: dict[tuple, int] = {}   # each key's fetch as shown: a later one replaces it
        self.older_pages: dict[str, int] = {}   # each conversation's pages asked for before its last (older, #347)
        self.waiting: dict[tuple, tuple[int, object]] = {}   # fetched in the background, for the next refresh
        self.dirty: set[tuple] = set()   # what the events say moved, to fetch
        self.asked: set[tuple] = set()   # what the TUI asked for since the last refresh
        self.wanted: set[tuple] = set()  # ... and before it: what the background keeps up to date
        self.seq = 0
        self.forced = True   # the next refresh fetches at once: the first, and after a command
        self.lock = threading.Condition()
        self.local = threading.local()   # deferred: this thread's commands leave their refetch to it (#385)
        self.expecting: dict[tuple[str, str], list[dict]] = {}   # each item's changes shown before the daemon has them (expect)
        # those let go (expected) while the inbox shown predates a fetch_now that failed, the seq it
        # took: they stay laid over it until an inbox fetched after that is shown (apply)
        self.letting_go: list[dict] = []
        self.unfetched = -1
        self.asides: list[Callable[[], object]] = []   # writes nobody waits on, to send in order (aside)
        self.aside_thread: threading.Thread | None = None
        self.tour_kept: list[list] = []
        self.session_expecting: dict[str, list[dict]] = {}   # each session's changes shown before the daemon has them (expect_session)
        # those let go while the sessions shown predate a fetch_now that failed, as letting_go
        self.session_letting_go: list[dict] = []
        self.sessions_unfetched = -1   # the tour's changes shown before a fetch has them (tour_change)
        self.stopping = False
        self.threads: list[threading.Thread] = []
        self.last_event: str | None = None
        self.layout: dict | None = None   # the kept splitter sizes, read once
        self.stream_socket = None   # the stream's connection, while it's open
        self.refusal: str | None = None   # why the daemon refuses this client, said once
        self.daemon_code: str | None = None   # the code of the daemon first joined, from its /hello
        self.own_code = fingerprint.code()   # this app's code, as loaded
        self.replaced: str | None = None   # why the app must be restarted, once its daemon was replaced (#335)
        self.in_flight = False   # the fetching thread is fetching what it took from dirty
        # the sessions and the inbox as shown, stamped: moved by each answer of the daemon's
        # applied, so a paint that finds it where it left it has nothing new to read (#327)
        self.version = 0
        self.inbox_version = 0   # ... and the inbox's alone: a session's heartbeat leaves it (paint_items)
        self.stamped: dict[str, object] = {}   # the sessions and the inbox as the version stamps them
        # the inbox's items as the daemon last stamped them, by key, in id order, and that stamp
        # (epoch, version): asked for as "since", so the daemon sends only what changed (#385).
        # None from a daemon on older code, which sends every item each time
        self.inbox_rows: dict[tuple, dict] = {}
        self.inbox_at: tuple[str, int] | None = None

    def make_http(self, read: float):
        """A connection whose every request carries the token."""
        h = self.httpx
        return h.Client(base_url=self.url, timeout=h.Timeout(read, connect=CONNECT), transport=self.transport,
                        headers={"Authorization": auth.header(self.token)})

    # the hub's events, said on the TUI's thread

    def listen(self, listener: Callable[[Event], None]) -> None:
        self.listeners.append(listener)

    def emit(self, event: Event) -> None:
        for listener in self.listeners:
            listener(event)

    def start(self, post: Callable[[Callable[[], None]], None] | None = None) -> None:
        """The stream and the fetching, on threads of their own: not in synchronous mode."""
        if post is not None:
            self.post = post
        if self.synchronous or self.threads:
            return
        for target, name in ((self.stream, "wheelhouse-stream"), (self.fetching, "wheelhouse-fetch")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self.threads.append(thread)

    def disconnect(self) -> None:
        with self.lock:   # the settings kept as the app closes are sent first (aside), for a while
            self.lock.wait_for(lambda: not self.asides, timeout=ASIDE_WAIT)
            self.stopping = True
            self.lock.notify_all()
        self.http.close()
        stream = self.stream_socket
        if stream is not None:   # its read, waiting on the next event, ends now
            with contextlib.suppress(Exception):
                stream.get_extra_info("socket").shutdown(socket.SHUT_RDWR)

    # requests

    def request(self, method: str, path: str, body=None, key: str | None = None, timeout: float | None = None,
                headers: dict | None = None):
        """One request, answered as JSON, or Refused with the daemon's error (a 401 for a
        token that isn't the daemon's). Unreachable if it couldn't connect; the httpx error
        as it is if the answer was lost after sending."""
        if not self.connected and self.threads:   # lost: the stream says when it's back, so not tried meanwhile
            raise Unreachable(UNREACHABLE)
        headers = {**({"Idempotency-Key": key} if key else {}), **(headers or {})}
        try:
            r = self.http.request(method, path, json=body, headers=headers,
                                  **({"timeout": timeout} if timeout is not None else {}))
        except (self.httpx.ConnectError, self.httpx.ConnectTimeout, self.httpx.PoolTimeout) as e:
            raise Unreachable(UNREACHABLE) from e
        if r.status_code >= 400:
            try:
                data = r.json()
            except ValueError:
                data = {}
            raise Refused(r.status_code, data.get("error") or f"the daemon answered {r.status_code}",
                          data.get("type", ""), data if isinstance(data, dict) else {})
        return r.json()

    def get(self, path: str, params: dict | None = None):
        if params:
            path = str(self.httpx.URL(path, params=params))
        return self.request("GET", path)

    def command(self, path: str, body: dict | None = None, refetch: str = "now"):
        """A command, sent with an Idempotency-Key of its own: sent again once with the same
        key if its answer was lost, so it's done once. Raises what the hub would (SessionGone,
        KeyError, ValueError); otherwise the daemon's JSON. What it changed: with refetch "now",
        fetched by the next read, at once; "later", by the fetching thread, shown at a refresh
        once it lands; "none", by the caller (mark_seen). A client with no threads of its own
        (synchronous) always fetches at the next read (#268). On the command lane (deferred), the
        answer brings the inbox as the command left it (X-Inbox-Since), waiting for land, so
        fetch_now needn't fetch it (#385)."""
        key = str(uuid.uuid4())
        sent = False   # once it may have reached the daemon, a failure is LOST, never "nothing was sent"
        lane = getattr(self.local, "deferred", False) and self.threads
        if lane:   # the last command sent decides: one that raises or brings none leaves fetch_now to fetch it
            self.local.brought = False
        try:
            for attempt in range(2):
                try:
                    if not lane:
                        return self.request("POST", path, {} if body is None else body, key)
                    seq = self.next_seq()
                    with self.lock:
                        since = self.since()
                    answer = self.request("POST", path, {} if body is None else body, key,
                                          headers={"X-Inbox-Since": since or ""})
                    if isinstance(answer, dict) and isinstance(answer.get("inbox"), dict):
                        self.local.brought = True
                        with self.lock:
                            if ("inbox",) not in self.waiting or self.waiting[("inbox",)][0] < seq:
                                self.waiting[("inbox",)] = (seq, answer.pop("inbox"))
                    return answer
                except Unreachable:
                    if sent:
                        raise Unreachable(LOST) from None
                    raise
                except self.httpx.TransportError:
                    sent = True
                    if attempt:
                        raise Unreachable(LOST) from None
                    time.sleep(0.5)
        except Refused as e:
            raise hub_error(e) from None
        finally:
            with self.lock:
                if getattr(self.local, "deferred", False) and self.threads:
                    pass   # sent on the app's command lane, which fetches what it changed itself (deferred)
                elif refetch == "now" or not self.threads:
                    self.forced = True
                elif refetch == "later":
                    self.dirty |= {("sessions",), ("inbox",)}
                    self.lock.notify_all()

    def done(self, path: str, body: dict | None = None) -> Done:
        """A command answered as the hub's Done: one that couldn't reach the daemon, or
        that the daemon failed, did nothing the person can see, and says so."""
        try:
            data = self.command(path, body)
        except Unreachable as e:
            return Done(False).say(str(e), "error")
        except Refused as e:   # a token refused said as the stream, refresh and fetch say it
            return Done(False).say(self.refusal_of(e), "error")
        return Done(data.get("ok", True), [Event("notice", n["text"], n.get("severity", "information"))
                                          for n in data.get("notices", [])], data.get("denied", False), data.get("sid"))

    # the sessions, as of the last refresh

    def refresh(self) -> None:
        """What the TUI shows, up to date where the hub in process would read the store: at
        once after a command, else what the events have fetched meanwhile, swapped in. The
        threads and conversations shown before but not since are let go, so one shown again
        later is fetched again rather than shown as it was."""
        if self.synchronous:
            if self.before_fetch is not None:
                self.before_fetch()
            with self.lock:
                self.forced = True
        with self.lock:
            for key, (seq, data) in self.waiting.items():
                if seq > self.shown_seq.get(key, -1):
                    self.apply(key, data, seq)
            self.waiting.clear()
            self.wanted, self.asked = self.asked, set()
            for key in [k for k in self.cache if k not in self.wanted]:
                self.forget(key)
        self.catch_up()

    def sessions_loaded(self) -> bool:
        """Whether the daemon's sessions list has been fetched and shown (not dropped since):
        before then the app's list is empty, not the daemon's (#277)."""
        with self.lock:
            return ("sessions",) in self.shown_seq

    def catch_up(self) -> None:
        """After a command, what it changed, fetched before anything is read again: the
        sessions and the inbox at once. The threads and conversations held are kept, shown as
        they were, and fetched again by the fetching thread, so a row clicked next isn't fetched
        on the UI thread (#385); with no threads of its own (synchronous), let go and fetched
        when next shown, as the hub in process, whose next read of the store had it."""
        with self.lock:
            if not self.connected and self.threads:   # lost: fetched once the stream is back
                return
            forced, self.forced = self.forced, False
            if forced and self.threads:
                self.dirty |= set(self.cache)
                self.lock.notify_all()
            elif forced:
                for key in list(self.cache):
                    self.forget(key)
        if forced:
            try:
                for key in (("sessions",), ("inbox",)):
                    seq = self.next_seq()
                    data = self.fetch(key)
                    with self.lock:
                        self.apply(key, data, seq)
            except (Unreachable, self.httpx.TransportError):
                with self.lock:
                    self.forced = True   # the next refresh tries again
            except Refused as e:   # busy (503), or the token refused (401): the next refresh tries again
                with self.lock:
                    self.forced = True
                if e.status != 503:
                    self.refused(self.refusal_of(e))

    def fetch_now(self) -> None:
        """The sessions and the inbox fetched now, on the caller's thread (never the UI's: a
        worker's), into waiting for land or the next refresh. One that fails, however (the
        daemon lost, bad JSON, the client closed under it by a stream revive), is left to the
        fetching thread, and an expect let go meanwhile stays shown until it has (expected).
        The inbox isn't fetched if the command just sent on this thread brought it (command)."""
        brought, self.local.brought = getattr(self.local, "brought", False), False
        for key in (("sessions",),) if brought else (("sessions",), ("inbox",)):
            seq = self.next_seq()
            try:
                data = self.fetch(key)
            except Exception:
                with self.lock:
                    self.dirty.add(key)
                    if key == ("inbox",):
                        self.unfetched = max(self.unfetched, seq)
                    else:
                        self.sessions_unfetched = max(self.sessions_unfetched, seq)
                    self.lock.notify_all()
                continue
            with self.lock:
                if key not in self.waiting or self.waiting[key][0] < seq:
                    self.waiting[key] = (seq, data)

    @contextlib.contextmanager
    def deferred(self):
        """The commands sent on this thread (the app's command lane, never the UI thread) leave
        what they changed to be fetched by the caller (fetch_now, then land on the UI thread), not
        by the next read, which is the UI thread's (#385)."""
        self.local.deferred, self.local.brought = True, False
        try:
            yield
        finally:
            self.local.deferred = False

    def expect(self, sid: str, ref: str, **fields) -> object:
        """A command's change to an item shown now, before the daemon has it (#385): its fields
        as the command will leave them, laid over whatever a fetch brings meanwhile, until let go
        (expected). The token to let go of it by. The version isn't moved: the caller draws the
        change itself, sparing a whole paint of the inbox (#385)."""
        token = dict(fields)
        with self.lock:
            self.expecting.setdefault((sid, ref), []).append(token)
            self.overlay(moved=False)
        return token

    def expected(self, token: object) -> None:
        """An expect let go, as its command lands, done or not: the item as fetched from now, the
        version moved only if that differs from what was shown (a command that failed). With the
        inbox shown older than a fetch_now that failed, kept until a fresh one is (apply): else
        a pin that was done would flicker off until then."""
        with self.lock:
            if self.shown_seq.get(("inbox",), -1) < self.unfetched:
                self.letting_go.append(token)
                return
            self.let_go([token])

    def let_go(self, gone: list) -> None:
        """The expects in gone dropped, the inbox laid out again (under the lock), the version
        moved only if that changes what was shown."""
        shown = dict(self.by_key)
        for key, tokens in list(self.expecting.items()):
            tokens[:] = [t for t in tokens if not any(t is g for g in gone)]
            if not tokens:
                del self.expecting[key]
        self.overlay(moved=False)
        if any(self.by_key.get(key) != it for key, it in shown.items()):
            self.version += 1
            self.inbox_version += 1

    def expect_session(self, sid: str, **fields) -> object:
        """As expect, for a session's row (a drag's place, #391): laid over every sessions fetch
        until let go (expected_session). The caller draws it."""
        token = dict(fields)
        with self.lock:
            self.session_expecting.setdefault(sid, []).append(token)
            self.lay_sessions()
        return token

    def expected_session(self, token: object) -> None:
        """An expect_session let go, as its command lands: the session as fetched from now. With
        the sessions shown older than a fetch_now that failed, kept until a fresh fetch is shown,
        as expected keeps an item's."""
        with self.lock:
            if self.shown_seq.get(("sessions",), -1) < self.sessions_unfetched:
                self.session_letting_go.append(token)
                return
            self.let_go_sessions([token])

    def let_go_sessions(self, gone: list) -> None:
        """The session expects in gone dropped, the sessions laid out again (under the lock)."""
        for sid, tokens in list(self.session_expecting.items()):
            tokens[:] = [t for t in tokens if not any(t is g for g in gone)]
            if not tokens:
                del self.session_expecting[sid]
        self.lay_sessions()
        self.version += 1

    def lay_sessions(self) -> None:
        """The sessions as fetched, with the changes expected laid over them (under the lock)."""
        raw = self.stamped.get("sessions")
        if raw is None:
            return
        self.views = [{**s, **{k: v for t in self.session_expecting.get(s["id"], ()) for k, v in t.items()}}
                      for s in raw]
        self.by_id = {s["id"]: s for s in self.views}

    def overlay(self, moved: bool = True) -> None:
        """The inbox as fetched, with the changes expected laid over it, as shown (under the lock);
        moved on (version, unless not moved) so the next paint reads it."""
        raw = self.stamped.get("inbox")
        if raw is None:
            return
        items = []
        for it in raw["items"]:
            for fields in self.expecting.get((it["session_id"], it["ref"]), ()):
                it = {**it, **fields}
            items.append(it)
        self.items = items
        self.by_key = {(it["session_id"], it["ref"]): it for it in items}
        self.sets = self.sets._replace(items=items)
        if moved:
            self.version += 1
            self.inbox_version += 1

    def land(self) -> None:
        """What fetch_now brought, shown now, on the UI thread: the sessions and the inbox
        alone, the rest left for the next refresh."""
        with self.lock:
            for key in (("sessions",), ("inbox",)):
                if key in self.waiting:
                    seq, data = self.waiting.pop(key)
                    if seq > self.shown_seq.get(key, -1):
                        self.apply(key, data, seq)

    def next_seq(self) -> int:
        with self.lock:
            self.seq += 1
            return self.seq

    def forget(self, key: tuple) -> None:
        self.cache.pop(key, None)
        self.shown_seq.pop(key, None)

    def fetch(self, key: tuple):
        kind = key[0]
        if kind == "sessions":
            return self.get("/sessions")
        if kind == "inbox":
            with self.lock:
                since = self.since()
            return self.get("/inbox", {"since": since} if since else None)
        if kind == "usage":
            return self.get("/usage")
        try:
            if kind == "thread":
                return self.get(f"/items/{key[1]}/{quote(key[2], safe='')}/thread")
            if kind == "conversation":
                older = self.older_pages.get(key[1])
                return self.get(f"/sessions/{key[1]}/conversation", {"older": older} if older else None)
            if kind == "doc":
                have = (self.cache.get(key) or {}).get("stamp")
                return self.get(f"/items/{key[1]}/{quote(key[2], safe='')}/document", {"have": have} if have else None)
            if kind == "file":
                have = (self.cache.get(key) or {}).get("stamp")
                try:
                    return self.get("/docs", {"path": key[1], **({"have": have} if have else {})})
                except Refused as e:
                    if e.status == 403:   # outside every doc root: said where the doc would show
                        return {"refused": e.error}
                    raise
            return self.get(f"/items/{key[1]}/{quote(key[2], safe='')}/conversation")
        except Refused as e:
            if e.status == 404:   # gone
                return None
            raise

    def since(self) -> str | None:
        """The inbox's stamp as held, for the daemon to send what changed since (under the lock)."""
        return f"{self.inbox_at[0]}:{self.inbox_at[1]}" if self.inbox_at else None

    def merged(self, data: dict) -> dict | None:
        """An inbox answer as a whole inbox, its items in id order, as a full one is (under the
        lock): a delta's rows laid over those held and its keys gone dropped. None if it can't be
        laid over what's held, which is then fetched again: a delta from another daemon, one
        since a version newer than held (the changes between would be missed), or any answer
        older than held (two fetches answered out of turn). A daemon on older code stamps
        nothing: every answer is full."""
        if "version" not in data:
            self.inbox_rows, self.inbox_at = {}, None
            return data
        at = (data["epoch"], data["version"])
        held = self.inbox_at
        if held is not None and held[0] == at[0] and at[1] < held[1]:
            return None   # older than what's shown
        rest = {k: v for k, v in data.items() if k not in ("epoch", "version", "delta", "since", "removed", "items")}
        if not data.get("delta"):
            rows = {(it["session_id"], it["ref"]): it for it in data["items"]}
        elif held is None or held[0] != at[0] or data["since"] > held[1]:
            return None   # laid over nothing, another daemon's rows, or with changes between missed
        else:
            rows, grew = dict(self.inbox_rows), False
            for key in data["removed"]:
                rows.pop(tuple(key), None)
            for it in data["items"]:
                key = (it["session_id"], it["ref"])
                grew = grew or key not in rows or rows[key]["id"] != it["id"]
                rows[key] = it
            if grew:
                rows = dict(sorted(rows.items(), key=lambda kv: kv[1]["id"]))
        self.inbox_rows, self.inbox_at = rows, at
        return {"items": list(rows.values()), **rest}

    def apply(self, key: tuple, data, seq: int) -> None:
        """A fetch's answer, as shown from now: under the lock. An inbox delta that can't be laid
        over what's held (merged) is let go and the inbox fetched again."""
        kind = key[0]
        if kind == "inbox":
            data = self.merged(data)
            if data is None:
                self.dirty.add(key)
                self.forced = self.forced or not self.threads
                self.lock.notify_all()
                return
        self.shown_seq[key] = seq
        if kind in ("sessions", "inbox") and data != self.stamped.get(kind):   # the same again moves nothing
            self.stamped[kind] = data
            self.version += 1
            if kind == "inbox":
                self.inbox_version += 1
        if kind == "sessions":
            self.views = data
            self.by_id = {s["id"]: s for s in data}
            self.statuses = {s["id"]: s["liveness"] for s in data}
            self.relaunching = {s["id"] for s in data if s["status"] == "relaunching"}
            self.compacting = {s["id"] for s in data if s.get("compacting")}
            if self.session_letting_go and seq > self.sessions_unfetched:   # fresh since a fetch_now failed
                gone, self.session_letting_go = self.session_letting_go, []
                self.let_go_sessions(gone)
            if self.session_expecting:   # any still expected, laid over this fetch, fresh or not
                self.lay_sessions()
        elif kind == "inbox":
            self.items = data["items"]
            self.by_key = {(it["session_id"], it["ref"]): it for it in self.items}
            self.draft_rows = data["drafts"]
            self.sets = Inbox(self.items, {tuple(k) for k in data["processing"]},
                              {(d["session_id"], d["item_ref"]) for d in data["drafts"]},
                              {tuple(k) for k in data["awaiting"]})
            self.tutorial_state = data["tutorial"]
            self.tour_kept = [c for c in self.tour_kept if c[1] is None or seq < c[1]]   # fetched after: has it
            for lay, _ in self.tour_kept:
                lay(self.tour_state())
            if self.letting_go and seq > self.unfetched:   # fresh since a fetch_now failed (expected)
                gone, self.letting_go = self.letting_go, []
                self.let_go(gone)
            elif self.expecting:
                self.overlay(moved=False)   # moved above, if the fetch brought anything new
            self.sdk = data.get("sdk", False)   # a daemon on older code doesn't say: off
            if features.sdk_enabled() and not self.sdk and not self.elsewhere and not self.sdk_said:
                self.sdk_said = True   # this app asked for SDK mode, but joined a daemon running without it
                self.post(lambda: self.emit(Event("notice", TAB_MODE_DAEMON, "warning")))
            mode, chosen = data.get("usage_mode"), self.usage_chosen   # an older daemon's says none
            if not self.usage_mode_said and not self.elsewhere and mode and chosen and mode != chosen:
                self.usage_mode_said = True   # this app chose a mode the daemon it joined doesn't run
                said = USAGE_MODE_DAEMON.format(mode=mode, chosen=chosen)
                self.post(lambda: self.emit(Event("notice", said, "warning")))
        elif kind == "usage":
            self.usage.read = data.get("read") or {}   # an older daemon's has none: taken as fresh
            self.usage.limits = {k: tuple(v) for k, v in data["limits"].items()}
            self.usage.failed = data["failed"]
        elif not (kind in ("doc", "file") and data and data.get("same")):   # a doc unchanged keeps what it has
            self.cache[key] = data

    def shown(self, key: tuple):
        """A thread or conversation as shown: fetched now, the first time it's asked for
        since it was let go, as the hub in process read it; after that kept up to date by
        the events. None if it has gone."""
        self.catch_up()
        with self.lock:
            self.asked.add(key)
            if key in self.cache or (not self.connected and self.threads):   # lost: what it had, if anything
                return self.cache.get(key)
        seq = self.next_seq()
        try:
            data = self.fetch(key)
        except (Unreachable, self.httpx.TransportError):
            return None
        except Refused as e:
            if e.status == 503:
                with self.lock:
                    self.dirty.add(key)   # being read: the background fetches it once it's free
                    self.lock.notify_all()
            else:
                self.refused(self.refusal_of(e))
            return [] if key[0] not in ("thread", "doc", "file") else None
        with self.lock:
            if seq > self.shown_seq.get(key, -1):
                self.apply(key, data, seq)
            return self.cache.get(key)

    @property
    def sessions(self) -> list[dict]:
        self.catch_up()
        return self.views

    def status(self, sid: str) -> str | None:
        return self.statuses.get(sid)

    def view(self, sid: str) -> dict | None:
        self.catch_up()
        return self.by_id.get(sid)

    def running(self, sid: str) -> bool:
        return self.statuses.get(sid) in RUNNING

    def dead(self, sid: str) -> bool:
        return self.statuses.get(sid) == "dead"

    def stale(self, sid: str) -> bool:
        return bool((v := self.view(sid)) and v["stale"])

    def sends_now(self, sid: str) -> bool:
        return bool((v := self.view(sid)) and v["sends_now"])

    def busy(self, sid: str) -> bool:
        return bool((v := self.view(sid)) and v["busy"])

    def shown_status(self, sid: str) -> str:
        v = self.view(sid)
        return v["status"] if v else "dead"

    def pending(self, sid: str) -> str | None:
        return requested(self.row(sid))

    def row(self, sid: str):
        """The session's row as last served, or SessionGone."""
        v = self.view(sid)
        if v is None:
            raise SessionGone(sid)
        return v

    def session(self, sid: str):
        return self.view(sid)

    def context_size(self, s) -> int | None:
        return (s.get("context") or {}).get("tokens") or None

    @staticmethod
    def model_state(s) -> dict:
        return s["model_state"]

    def relaunchable(self) -> list[str]:   # as hub.Hub.relaunchable: Available, or running on older code
        return [s["id"] for s in self.sessions if (self.dead(s["id"]) and not s["parked"])
                or (self.stale(s["id"]) and self.statuses.get(s["id"]) in ("live", "stalled"))]

    def background(self) -> None:
        pass   # the daemon's hub does its reading

    def finish_relaunches(self) -> None:
        pass   # the daemon carries a Relaunch on, whether or not a client is open

    # the inbox and what it opens

    def inbox(self, sid: str | None) -> Inbox:
        """As LocalClient.inbox has it: every unparked session's items, or one session's; the
        coordinator's with the items it has flagged (flag_why), but those finished (#413)."""
        self.catch_up()
        if sid and is_coordinator(self.session(sid)):
            items = [it for it in self.items if it["session_id"] == sid
                     or (it.get("flag_why") is not None and standing(it) != "finished")]
        else:
            items = [it for it in self.items
                     if (it["session_id"] == sid if sid else not it["session_parked"])]
        return self.sets._replace(items=items)
    def item(self, sid: str, ref: str):
        self.catch_up()
        return self.by_key.get((sid, ref))

    def drafts(self, sid: str | None = None) -> list[dict]:
        self.catch_up()
        return [d for d in self.draft_rows if sid is None or d["session_id"] == sid]

    def thread(self, sid: str, ref: str):
        data = self.shown(("thread", sid, ref))
        return None if data is None else (data["item"], data["messages"])

    def conversation(self, sid: str) -> list[tuple[str, str]] | None:
        return blocks(self.shown(("conversation", sid)))

    def older(self, sid: str) -> None:
        """A page more of a session's conversation, from before what it shows (Hub.older,
        #347): fetched again in the background, asking for it, and shown once it lands; with
        no threads, at the next read."""
        key = ("conversation", sid)
        with self.lock:
            self.older_pages[sid] = self.older_pages.get(sid, 0) + 1
            if self.threads:
                self.dirty.add(key)
                self.lock.notify_all()
            else:
                self.forget(key)

    def at_end(self, sid: str) -> None:
        """A session's conversation scrolled back to its end (Hub.at_end, #347): fetched
        again, asking for its last page alone, so the daemon may let the pages before it go."""
        key = ("conversation", sid)
        with self.lock:
            if self.older_pages.pop(sid, None) and self.threads:
                self.dirty.add(key)
                self.lock.notify_all()

    def has_conversation(self, sid: str) -> bool:
        """Whether a session's conversation is here already, so conversation() answers without
        a request to the daemon: the app asks for one that isn't on a thread (#327)."""
        with self.lock:
            return ("conversation", sid) in self.cache or self.synchronous

    def agent_conversation(self, sid: str, ref: str) -> list[tuple[str, str]] | None:
        """A subagent item's own conversation; None, unasked, for any other item."""
        item = self.item(sid, ref)
        if item is None or item["kind"] != "agent":
            return None
        return blocks(self.shown(("agent", sid, ref)))

    def unfollow_agent(self) -> None:
        pass   # the daemon follows the last two asked for, whoever asked

    def document(self, sid: str, ref: str) -> dict | None:
        """A doc item's file, as Hub.document reads it; None, unasked, for any other item."""
        item = self.item(sid, ref)
        if item is None or item["kind"] != "doc":
            return None
        return self.shown(("doc", sid, ref))

    def read_doc(self, path: str) -> dict | None:
        """A doc under a module's doc root (/docs), kept up to date as a doc item's is;
        {"refused": why} for a path outside them, None if it couldn't be read."""
        return self.shown(("file", path))

    def grant_doc(self, sid: str, ref: str) -> dict:
        """A doc editor opened on a doc item (/docs/grant, Hub.grant_doc): its file still read
        and saved once the item has gone with its session. {} if refused or unreachable: a
        save then says why."""
        try:
            return self.request("POST", "/docs/grant", {"sid": sid, "ref": ref}, str(uuid.uuid4()))
        except (Refused, Unreachable, self.httpx.TransportError):
            return {}

    def write_doc(self, path: str, text: str, mtime_ns: int | None, force: bool = False) -> dict:
        """The doc editor's save (/docs/write), answered as LocalClient's (docroots.save). Saved,
        the doc as kept here is the text written, so a paint before the next fetch shows it,
        not the text before (a doc item's, by its path, and a module's)."""
        body = {"path": path, "text": text, "mtime_ns": mtime_ns, "force": force}
        try:
            done = self.request("POST", "/docs/write", body, str(uuid.uuid4()))
        except Refused as e:
            if e.status == 409:   # the file's text now kept too, so a Reload never shows the text before
                self.wrote(path, e.data.get("text", ""), e.data.get("mtime_ns"), e.data.get("stamp"))
                return {"conflict": True, "mtime_ns": e.data.get("mtime_ns"), "stamp": e.data.get("stamp"),
                        "text": e.data.get("text", ""), "error": e.error}
            if e.status == 404 and e.kind == "Refused":
                return {"gone": True, "error": e.error}
            return {"refused": self.refusal_of(e)}
        except (Unreachable, self.httpx.TransportError) as e:
            return {"refused": str(e) or UNREACHABLE}
        self.wrote(done["path"], text, done["mtime_ns"], done["stamp"])
        return done

    def wrote(self, path: str, text: str, mtime_ns: int | None, stamp: str | None) -> None:
        """A doc's file as a save left it, or as a 409 found it: kept as its text here, a doc
        item's and a module's alike, so a paint before the next fetch shows it."""
        real = os.path.realpath(path)
        with self.lock:
            for key, data in list(self.cache.items()):
                if key[0] in ("doc", "file") and isinstance(data, dict) and data.get("path") \
                        and os.path.realpath(data["path"]) == real:
                    self.cache[key] = {**data, "text": text, "stamp": stamp, "gone": None, "mtime_ns": mtime_ns}
                    self.shown_seq[key] = self.next_seq()   # a fetch sent before this one lands as stale
            self.forced = True

    def call_module(self, mid: str, path: str, body: dict | None = None):
        """A module's own route (api.Context.call): a GET without a body, a POST, sent once
        with an Idempotency-Key, with one. api.Refused for any failure, 503 for no daemon."""
        try:
            if body is None:
                return self.request("GET", f"/m/{mid}/{path}", timeout=MODULE_TIMEOUT)
            return self.request("POST", f"/m/{mid}/{path}", body, str(uuid.uuid4()), MODULE_TIMEOUT)
        except Refused as e:
            raise api.Refused(e.status, e.error) from None
        except (Unreachable, self.httpx.TransportError) as e:
            raise api.Refused(503, str(e) or UNREACHABLE) from None
        finally:
            if body is not None:
                with self.lock:
                    self.forced = True

    def asking(self, target):
        item = target and target[1] and self.item(*target)
        return item if item and item["kind"] == "permission" and item["status"] == "open" else None

    def notes_question(self, target):
        """As Hub.notes_question: the daemon marks the item, as it serves no answers."""
        item = target and target[1] and self.item(*target)
        return item if item and item["status"] == "open" and item.get("notes_wait") else None

    def compact_question(self, target):
        """As Hub.compact_question: the daemon marks the item, as it serves no answers."""
        item = target and target[1] and self.item(*target)
        return item if item and item["status"] == "open" and item.get("compact_question") else None

    def warm(self, sid: str) -> bool:
        return bool((v := self.view(sid)) and v.get("warm"))

    def cache_expires(self, sid: str) -> float | None:
        return (v := self.view(sid)) and v.get("cache_expires")

    def context_tokens(self, sid: str) -> int:
        return ((v := self.view(sid)) and (v.get("context") or {}).get("tokens")) or 0

    def adoptable(self) -> list[adopt.Candidate]:
        try:
            return [adopt.Candidate(**c) for c in self.get("/adoptable")]
        except (Unreachable, Refused, self.httpx.TransportError):
            return []

    def fork_plan(self, sid: str) -> fork.Plan:
        """What Fork offers (Hub.fork_plan). Raises what the daemon answered, or Unreachable."""
        try:
            data = self.get(f"/sessions/{sid}/fork")
        except Refused as e:
            raise hub_error(e) from None
        return fork.Plan(**{**data, "tree": fork.Tree(**data["tree"]), "items": [tuple(i) for i in data["items"]]})

    def session_info(self, sid: str) -> dict:
        """The stats pane's session info (Hub.session_info). Raises what the daemon answered, or Unreachable."""
        try:
            return self.get(f"/sessions/{sid}/info")
        except Refused as e:
            raise hub_error(e) from None

    def running_pid(self, sid: str) -> int | None:
        try:
            return self.get(f"/adoptable/{sid}/running")["pid"]
        except (Unreachable, Refused, self.httpx.TransportError):
            return None

    def setting(self, key: str) -> str | None:
        """A kept splitter size: read once, at start, for every splitter."""
        if self.layout is None:
            try:
                self.layout = self.get("/settings")
            except (Unreachable, Refused, self.httpx.TransportError):
                self.layout = {}
        return self.layout.get(key)

    def set_setting(self, key: str, value: str | None) -> None:
        self.setting(key)
        self.layout[key] = value
        self.aside(functools.partial(self.quietly, "/settings", {"key": key, "value": value}))

    def aside(self, work: Callable[[], object]) -> None:
        """A write nobody waits on (a setting kept), sent off the caller's thread, the UI's, on a
        thread of its own, in the order asked (#385); at once with no threads (synchronous)."""
        if self.synchronous or not self.threads:
            work()
            return
        with self.lock:
            self.asides.append(work)
            if self.aside_thread is None:
                self.aside_thread = threading.Thread(target=self.sending_aside, name="wheelhouse-aside", daemon=True)
                self.aside_thread.start()
            self.lock.notify_all()

    def sending_aside(self) -> None:
        while True:
            with self.lock:
                while not self.asides and not self.stopping:
                    self.lock.wait()
                if not self.asides:
                    self.aside_thread = None
                    return
                work = self.asides[0]
            try:
                work()
            finally:
                with self.lock:
                    self.asides.pop(0)
                    self.lock.notify_all()

    MODELS_EVERY = 600.0   # seconds a read of GET /models is kept (#434)
    MODELS_RETRY = 30.0    # ... and a failed one, so Alt+N doesn't wait on a daemon that's down
    models_read: tuple[float, dict] | None = None   # (when it is next read, what was read)

    def model_choices(self) -> dict:
        """GET /models, read again once MODELS_EVERY old; the last read (or the built-in
        table) if the daemon can't say, kept MODELS_RETRY. Its names are learnt (models.learn),
        so a model this process's table doesn't know is named everywhere the TUI names one."""
        if self.models_read is None or time.monotonic() >= self.models_read[0]:
            try:
                read = self.get("/models")
                models.learn(read.get("names") or {})
                self.models_read = (time.monotonic() + self.MODELS_EVERY, read)
            except Exception:
                self.models_read = (time.monotonic() + self.MODELS_RETRY,
                                    self.models_read[1] if self.models_read else models.catalogue())
        return self.models_read[1]

    def steps_table(self) -> dict:
        return self.get("/settings/steps")

    def set_step(self, event: str, switch: str, on: bool | None) -> Done:
        return self.done(f"/settings/steps/{event}", {"switch": switch, "on": on})

    def choose_steps(self, ticks: dict[str, bool]) -> Done:
        return self.done("/settings/steps/choose", {"ticks": ticks})

    def tutorial(self) -> dict | None:
        return self.tutorial_state.get("facts")

    @property
    def tutorial_dir(self) -> str:
        return self.tutorial_state.get("dir", "")

    def should_offer(self) -> bool:
        return bool(self.tutorial_state.get("offer"))

    def see_features(self, ids: list[str], notes: str | None = None) -> None:
        def lay(tour: dict) -> None:
            if "seen" in tour:   # not known, it stays so: nothing offered
                tour["seen"] = sorted({*tour["seen"], *ids})
            if notes:
                tour["notes_seen"] = notes
        self.tour_change(lay, "/tour/seen", {"ids": ids, "notes": notes})

    def tour_state(self) -> dict:
        return self.tutorial_state.setdefault("tour", {})

    def tour_at(self, at: str | None) -> None:
        self.tour_change(lambda tour: tour.__setitem__("at", at), "/tour/at", {"at": at})

    def tour_change(self, lay: Callable[[dict], None], path: str, body: dict) -> None:
        """A change the tour made to its state (where it is, a feature seen), shown at once and
        sent off the UI thread, in order (aside, #391). Laid over each inbox fetched meanwhile
        (apply), until one fetched after it was made: an inbox fetch already under way would
        show it undone again (#268)."""
        change: list = [lay, None]   # and the seq a fetch must pass to have it, once made
        with self.lock:
            self.tour_kept.append(change)
            lay(self.tour_state())

        def send() -> None:
            made = False
            try:
                made = self.quietly(path, body, refetch="now")
            finally:
                with self.lock:
                    change[1] = self.next_seq()
                    if not made:   # not kept: shown as the daemon has it once the inbox is fetched again
                        self.dirty.add(("inbox",))
                        self.lock.notify_all()
        self.aside(send)

    def quietly(self, path: str, body: dict, refetch: str = "later") -> bool:
        """A command nobody waits to hear about (a splitter's size, a feature the tour
        showed, a decision seen by the dwell): one that can't reach the daemon is let go. What
        it changed is fetched off the UI thread (command's refetch, #268)."""
        try:
            return self.command(path, body, refetch).get("ok", True)
        except (Unreachable, Refused, SessionGone, KeyError, ValueError):
            return False

    def away(self) -> dict:
        """As the hub's (Hub.away), read now: {} when the daemon can't be reached."""
        try:
            return self.get("/away")
        except (Unreachable, Refused, self.httpx.TransportError):
            return {}

    def note_input(self, at: str) -> None:
        self.quietly("/away/input", {"at": at})

    # the person's commands, as the hub's (hub.Hub)

    def relaunch(self, sid: str) -> Done:
        return self.done(f"/sessions/{sid}/relaunch")

    def stop_host(self, sid: str, host: tuple) -> Done:
        return self.done(f"/sessions/{sid}/relaunch", {"host": list(host)})

    def compact_then_relaunch(self, sid: str, host: tuple) -> Done:
        return self.done(f"/sessions/{sid}/relaunch", {"host": list(host), "compact": True})

    def compact_first(self, sid: str) -> bool:
        """Whether Relaunch should offer to compact first (Hub.compact_first)."""
        return bool((v := self.view(sid)) and v.get("compact_first"))

    def relaunch_all(self, sids: list[str]) -> Done:
        return self.done("/relaunch-all", {"sids": sids})

    def new_session(self, cwd: str, name: str, ticket: str, brief: str, runner: str, model: str | None = None,
                    effort: str | None = None) -> Done:
        return self.done("/sessions", {"cwd": cwd, "name": name, "ticket": ticket, "brief": brief, "runner": runner,
                                       "model": model, "effort": effort})

    def adopt(self, candidate: adopt.Candidate, name: str) -> Done:
        return self.done("/adopt", {"id": candidate.id, "name": name})

    def fork(self, sid: str, refs: list[str], branch: str | None = None) -> Done:
        return self.done(f"/sessions/{sid}/fork", {"refs": refs, "branch": branch})

    def answer_offer(self, take: bool | None) -> Done:
        return self.done("/tutorial/offer", {"take": take})

    def ask(self, sid: str, what: str, compact: bool = False) -> Done:
        return self.done(f"/sessions/{sid}/{what}", {"how": "ask", "compact": compact})

    def cancel_request(self, sid: str, what: str) -> Done:
        return self.done(f"/sessions/{sid}/{what}", {"how": "cancel"})

    def act_on_dead(self, sid: str, what: str) -> Done:
        return self.done(f"/sessions/{sid}/{what}", {"how": "now"})

    def force(self, sid: str, what: str) -> Done:
        return self.done(f"/sessions/{sid}/{what}", {"how": "force"})

    def unpark(self, sid: str) -> Done:
        return self.done(f"/sessions/{sid}/unpark")

    def rename(self, sid: str, name: str | None) -> Done:
        if name is None:   # cancelled
            return Done(False)
        return self.done(f"/sessions/{sid}/rename", {"name": name})

    def submit(self, target: tuple, text: str, now: bool = False) -> Done:
        action = "send-now" if now else "send"
        return self.done(f"/sessions/{target[0]}/{action}", {"text": text, "ref": target[1]})

    def answer_permission(self, sid: str, ref: str, decision: str, message: str = "") -> Done:
        return self.done(f"/items/{sid}/{quote(ref, safe='')}/permission", {"decision": decision, "message": message})

    def unqueue(self, msg_id: int) -> str | None:
        """A queued answer taken back: its text, or None if it went meanwhile. Unreachable
        if the daemon can't be reached, as the text is the person's to keep."""
        return self.command(f"/messages/{msg_id}/unqueue")["text"]

    def send_queue(self, sid: str) -> Done:
        return self.done(f"/sessions/{sid}/dispatch")

    def wake_and_send(self, sid: str, item_ref: str | None = None, text: str | None = None) -> Done:
        return self.done(f"/sessions/{sid}/wake", {"ref": item_ref, "text": text})

    def send_all(self) -> Done:
        return self.done("/dispatch")

    def toggle_mode(self, sid: str) -> Done:
        return self.done(f"/sessions/{sid}/mode")

    def host_command(self, sid: str, what: str, notes: str | None = None, then: str | None = None) -> Done:
        return self.done(f"/sessions/{sid}/{what}", {"notes": notes, "then": then} if what == "compact" else None)

    def open_shell(self, sid: str | None) -> Done:
        return self.done("/shell", {"sid": sid})

    def shell_dir(self, sid: str | None) -> tuple[str | None, str | None]:
        """Where a quick shell for the session opens (Hub.shell_dir)."""
        if not sid:
            return None, None
        try:
            cwd, gone = self.get(f"/sessions/{sid}/shell-dir")
        except Refused as e:
            raise hub_error(e) from None
        return cwd, gone

    def run_command(self, sid: str, ref: str, text: str, send: bool, now: bool = False) -> Done:
        return self.done(f"/items/{sid}/{quote(ref, safe='')}/run", {"text": text, "send": send, "now": now})

    def mcp(self, sid: str, do: str, server: str = "", url: str | None = None) -> Done:
        return self.done(f"/sessions/{sid}/mcp", {"do": do, "server": server, "url": url})

    def set_model(self, sid: str, model: str) -> Done:
        return self.done(f"/sessions/{sid}/model", {"model": model})

    def set_effort(self, sid: str, effort: str) -> Done:
        return self.done(f"/sessions/{sid}/effort", {"effort": effort})

    def mark_seen(self, sid: str, ref: str) -> bool:
        """Sent from a worker (WheelhouseApp.dwelt), never the UI thread, and what it changed
        fetched there too, for land to show (#268)."""
        if not (ok := self.quietly(f"/items/{sid}/{quote(ref, safe='')}/seen", {}, refetch="none")):
            return False
        self.fetch_now()
        return ok

    def notes_wait(self, sid: str, ref: str, abort: bool) -> Done:
        return self.done(f"/items/{sid}/{quote(ref, safe='')}/notes-wait", {"abort": abort})

    def close(self, sid: str, ref: str, closed: bool, status: str | None = None) -> Done:
        return self.done(f"/items/{sid}/{quote(ref, safe='')}/close", {"closed": closed} | ({"status": status} if status else {}))

    def delete_family(self, sid: str, ref: str) -> Done:
        return self.done(f"/items/{sid}/{quote(ref, safe='')}/delete-family", {})

    def set_pinned(self, sid: str, ref: str, pinned: bool) -> Done:
        return self.done(f"/items/{sid}/{quote(ref, safe='')}/pin", {"pinned": pinned})

    def all_items(self) -> list[dict]:
        """Every item, parked sessions' too, for the person's order (ordering.py)."""
        self.catch_up()
        return self.items

    def order(self, path: str, body: dict) -> Done:
        """An order written, as done has it, but said plainly when the daemon is too old to
        have the route (404)."""
        try:
            data = self.command(path, body)
        except Unreachable as e:
            return Done(False).say(str(e), "error")
        except Refused as e:
            return Done(False).say(OLD_DAEMON_ORDER if e.status == 404 else self.refusal_of(e), "error")
        return Done(data.get("ok", True))

    def reorder_items(self, group: str, keys: list[tuple[str, str]]) -> Done:
        """Written, and the rows held here in their new places at once: the list repaints in
        the new order, not the old until the daemon's next answer."""
        done = self.order("/order/items", {"group": group, "keys": [list(k) for k in keys]})
        if done.ok:
            for i, key in enumerate(keys):
                if (it := self.by_key.get(tuple(key[:2]))) is not None:
                    it["pos"], it["pos_group"] = i, key[2] if len(key) > 2 else group
        return done

    def reorder_sessions(self, group: str, sids: list[str]) -> Done:
        done = self.order("/order/sessions", {"group": group, "sids": sids})
        if done.ok:
            place = {sid: i for i, sid in enumerate(sids)}
            for s in self.views:
                if s["id"] in place:
                    s["pos"], s["pos_group"] = place[s["id"]], group
        return done

    # the stream and the fetching, on threads of their own

    def lost(self) -> None:
        """The daemon can't be reached: said once, on the TUI's thread, until it's back. The
        stream's to say, as it's the one that says when it's back: a request that fails while
        the stream holds is only that request's."""
        if self.connected:
            self.connected = False
            self.post(lambda: self.emit(Event("link", "daemon unreachable: reconnecting", "error")))

    def found(self) -> None:
        self.refusal = None
        if self.replaced == REPLACED_TOKEN:   # the token put right (the file read again): not replaced after all
            self.replaced = None
        if not self.connected:
            self.connected = True
            self.post(lambda: self.emit(Event("link", "reconnected to the daemon")))

    def refused(self, error: str) -> None:
        """The daemon answers, but refuses this client (a token that isn't its own): said
        once, until it's taken again."""
        if self.refusal is None:
            self.refusal = error
            self.post(lambda: self.emit(Event("notice", f"the daemon refused this client: {error}", "error")))

    def refusal_of(self, e: Refused) -> str:
        """What to say of a request refused: the token (401) as the stream says it, else
        what the daemon said."""
        if e.status == 401:
            return self.why_refused() if self.why_refused else REFUSED
        return e.error

    def stream(self) -> None:
        """The daemon's events, from its stream, for as long as the client runs: each
        marks what it moved to fetch. A stream that ends or can't connect is tried again,
        backing off, from the last event's id; a local daemon gone is started again
        (revive). A token refused is said as that, not as the daemon lost, and the local
        one's file is read again (revive) first, as it may have been put right: said only
        if the file's token is the one refused."""
        tries = 0
        http = self.make_http(STREAM_READ)
        try:
            while not self.stopping:
                refused = False
                try:
                    headers = {}
                    if self.last_event:
                        headers["Last-Event-ID"] = self.last_event
                    with http.sse("/events", headers=headers) as events:
                        if events.response.status_code == 401:
                            refused = True   # said once the token file is read again, if it's still this
                            raise self.httpx.TransportError("the token was refused")
                        if events.response.status_code != 200:
                            raise self.httpx.TransportError(f"the stream answered {events.response.status_code}")
                        tries = 0
                        self.stream_socket = events.response.extensions.get("network_stream")
                        if self.stopping:
                            return
                        self.check_replaced(http)
                        self.found()
                        for event in events:
                            if self.stopping:
                                return
                            self.heard(event.json())
                            self.last_event = event.id or self.last_event   # after: what it moved is marked
                except (self.httpx.TransportError, self.httpx.SSEError, ValueError, RuntimeError):
                    pass   # RuntimeError: its connection closed under it (disconnect); Unreachable is one
                if self.stopping:
                    return
                if not refused:
                    self.lost()
                refused_token = self.token if refused else None
                if self.revive is not None and (found := self.revive()) is not None:
                    url, token = found[0], found[1] or self.token
                    if (url, token) != (self.url, self.token):
                        self.url, self.token = url, token
                        http.close()
                        http = self.make_http(STREAM_READ)
                        old, self.http = self.http, self.make_http(TIMEOUT)
                        old.close()
                if refused and self.token == refused_token:   # not one about to be put right by the file
                    self.replaced = self.replaced or REPLACED_TOKEN   # the stream's 401 alone, never a fetch's error
                    self.refused(self.why_refused() if self.why_refused else REFUSED)
                with self.lock:
                    self.lock.wait(BACKOFF[min(tries, len(BACKOFF) - 1)])
                tries += 1
        finally:
            http.close()

    def check_replaced(self, http) -> None:
        """The daemon's code, as its /hello says: the first joined kept, and one on other code
        joined since (started under the app by an update, #335) said as replaced, once. An app
        on older code than its daemon can't count on their speaking alike: restarting it is the
        cure, not reconnecting."""
        try:
            code = http.get("/hello").json().get("code")
        except (self.httpx.TransportError, ValueError, AttributeError):
            return
        if self.daemon_code is None:
            self.daemon_code = code
        elif code not in (self.daemon_code, self.own_code) and self.replaced in (None, REPLACED_TOKEN):   # never one on the app's own
            self.replaced = REPLACED
            self.post(lambda: self.emit(Event("notice", REPLACED, "error")))

    def heard(self, event: dict) -> None:
        """An event: a notice said; anything else marks what it moved to fetch, and a
        thread or conversation not shown now let go, to be fetched afresh if it's shown again."""
        kind, sid = event["kind"], event.get("sid")
        if kind == "notice":
            self.post(lambda: self.emit(Event("notice", event.get("text", ""), event.get("severity", "information"), sid,
                                                 event.get("made"))))
            return
        with self.lock:
            kept = set(self.cache) | self.wanted | self.asked
            moved: set[tuple] = set()
            if kind in ("sessions", "stats"):
                moved.add(("sessions",))
            if kind == "items":
                moved |= {("inbox",)} | {k for k in kept if k[0] == "thread"}
            if kind == "thread":
                moved |= {k for k in kept if k[0] == "thread"}
            if kind == "conversation":
                moved |= {k for k in kept if k[0] == "conversation" and (sid is None or k[1] == sid)}
            if kind == "refetch":
                moved |= {("sessions",), ("inbox",), ("usage",)} | kept
            for key in moved:
                if key in self.cache and key not in self.wanted | self.asked:
                    self.forget(key)
            self.dirty |= moved
            self.lock.notify_all()

    def fetching(self) -> None:
        """What the events marked, fetched, each into waiting for the next refresh: the
        sessions and the inbox always, a thread or conversation only while it's shown. A
        subagent's conversation or a doc shown is fetched each second, and the usage each minute."""
        polled = usage = 0.0
        while True:
            with self.lock:
                while not self.stopping and not self.dirty:
                    now = time.monotonic()
                    if now - polled >= AGENT_POLL or now - usage >= USAGE_POLL:
                        break
                    self.lock.wait(min(AGENT_POLL - (now - polled), USAGE_POLL - (now - usage)))
                if self.stopping:
                    return
                now = time.monotonic()
                if now - polled >= AGENT_POLL:
                    polled = now
                    self.dirty |= {k for k in self.wanted | self.asked if k[0] in ("agent", "doc", "file")}
                if now - usage >= USAGE_POLL:
                    usage = now
                    self.dirty.add(("usage",))
                todo, self.dirty = self.dirty, set()
                shown = self.wanted | self.asked
                self.in_flight = True
            for key in sorted(todo):
                if key[0] in ("thread", "conversation", "agent", "doc", "file") and key not in shown:
                    continue
                seq = self.next_seq()
                try:
                    data = self.fetch(key)
                except Refused as e:
                    if e.status == 503:   # being read: tried again next time round
                        with self.lock:
                            self.dirty.add(key)
                    continue
                except (Unreachable, self.httpx.TransportError, RuntimeError):   # RuntimeError: closed (disconnect)
                    with self.lock:   # tried again once the stream is back, which refetches all
                        self.dirty |= {k for k in todo if k >= key}
                        if not self.stopping:
                            self.lock.wait(BACKOFF[-1])
                    break
                with self.lock:
                    if key not in self.waiting or self.waiting[key][0] < seq:
                        self.waiting[key] = (seq, data)
            with self.lock:
                self.in_flight = False


def hub_error(e: Refused) -> Exception:
    """A refusal as the hub in process raised it: a session gone, an item gone or decided
    already (KeyError), a bad value; else the refusal itself."""
    if e.kind == "SessionGone":
        gone = SessionGone()
        gone.args = (e.error,)
        return gone
    if e.status == 409 or e.kind == "KeyError":
        return KeyError(e.error)
    if e.kind == "ValueError":
        return ValueError(e.error)
    return e
