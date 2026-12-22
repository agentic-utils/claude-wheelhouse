"""The daemon: the wheelhouse's one hub, served over HTTP to its clients (.plan/remote.md,
phase 2). `claude-wheelhouse daemon` runs it, one per user, held by a lock file in the
state dir. The TUI starts it, or joins it, and acts through it (phase 2c); `--local`
still runs a hub of the TUI's own.

Queries are GETs answering JSON: the store's rows as they are, with what the hub works out
beside them. Commands are POSTs, each with an Idempotency-Key, answering what the hub's
command did (Done): a request sent again with the same key, within a day, gets the same
answer and is done once. What has moved goes out on GET /events, as Server-Sent Events:
invalidations, not data ({seq, kind, sid?, ref?}), each with a monotonic id, kept in a
short ring so a client reconnecting with Last-Event-ID gets what it missed, or "refetch"
when the ring no longer holds it. The hub's own notices (a relaunch finishing, a subagent
sync failing) go out the same way, as "notice".

It never binds 0.0.0.0: 127.0.0.1 by default, or the address given (the VPN interface's;
a LAN address would open it to everyone on that LAN). Every request must name the daemon in
its Host, and a POST from a browser page must come from the daemon's own origin, so a
hostile page can't drive it or read it by DNS rebinding. Every request, the event stream's
too, must carry the shared secret in the state dir (auth.py) as a bearer token, else 401,
so neither another user on the machine nor another machine on the VPN can read or drive
it without being given it. The
Idempotency-Key every command needs is the guard against cross-site requests too: a custom
header makes a page's request a CORS preflight, which the daemon never grants, so a page
can't send a command without it. It must never become optional."""

import asyncio
import contextlib
import dataclasses
import errno
import fcntl
import functools
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import sqlite3
import struct
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import uvicorn
from sse_starlette import EventSourceResponse
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import api, auth, away, docroots, features, fingerprint, liveness, models, served, steps, transcript, transcript_usage, tutorial
from .hub import Done, Event, Hub, compaction_entries, host_context
from .host import MCP_DOS
from .store import COMPACT_QUESTION, NOTES_SEEN, NOTES_WAIT, THEN, TOUR_AT, SessionGone, Store, compacting_now, inbox_rank, mode, runner, standing

ADDRESS = "127.0.0.1"   # the port is features.port()
TICK = 1.0           # seconds between the hub's refreshes, as the TUI's tick
RING = 1024          # events kept for a client that reconnects
PING = 15            # seconds between keep-alive comments on a quiet stream
MODULE_WAIT = 10.0   # seconds a module's route is waited on before 504 (it carries on, off the hub's thread)
MODULE_GETS = 4      # a module's queries under way at once: one more is refused 503 (Lane)
BUSY = "module {mid} is busy: {why}. Try again shortly"
READ_WAIT = 1.0      # seconds a conversation waits on a read of it under way before 503
LOCK = "daemon.lock"
LOCK_WAIT = 0.5      # seconds it waits on the lock: a client's glance at it is shorter
# what a change in the database may have moved: every session's row, the inbox, the threads,
# and the conversations, which show what's queued
STORE_KINDS = ("sessions", "items", "thread", "conversation")
# each table the queries read besides the sessions (store.MARKED) is marked by how many times
# it has been written, kept by triggers in the schema, so any change a client could see moves
# it, whoever writes it, two edits in the same second and a draft taken back and queued again
# under its id too. A read of two rows, whatever the history: a host's heartbeat, every
# second, writes only the sessions, which carry no mark
# what each mark moving moves: "sessions" is the rows but for heartbeat_at, "listed" what the
# inbox shows of each session (its name, and whether it's parked, which leaves its items
# out), "named" what a conversation shows of it (its name, its folder's name for a tab
# with none, and whether it runs in a tab)
MOVES = {"sessions": {"sessions"}, "listed": {"items"}, "named": {"conversation"}, "items": {"items", "thread"},
         "messages": {"items", "thread", "conversation"}}
HOW = {"ask": Hub.ask, "now": Hub.act_on_dead, "cancel": Hub.cancel_request, "force": Hub.force}
LAYOUT = "layout."   # the only settings a client reads and writes: the TUI's splitter sizes
# what the inbox leaves out of each item, as the item list shows none of it: the body and
# answer come with its thread, and seq is retired (store.RETIRED_TRIGGER). A PR's body, its URL,
# stays: the row shows its repo (#111)
UNLISTED = ("body", "answer", "seq", "changed")
# an item's columns only the store uses: seq retired (store.RETIRED_TRIGGER), changed its stamp (#391)
STORE_ONLY = ("seq", "changed")


class AlreadyRunning(RuntimeError):
    pass


class PortTaken(RuntimeError):
    """The port is another process's: another user's wheelhouse, most likely (features.PORT_TAKEN)."""


class Refused(Exception):
    """A request answered with an error status and its reason."""

    def __init__(self, status: int, error: str, headers: dict | None = None, extra: dict | None = None):
        super().__init__(error)
        self.status, self.error, self.headers, self.extra = status, error, headers, extra or {}


def checked_address(address: str) -> str:
    """The address to bind: an IP address, never the unspecified one (0.0.0.0 or ::)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise ValueError(f"{address!r} isn't an IP address: give 127.0.0.1 or the VPN interface's") from None
    if ip.is_unspecified:
        raise ValueError(f"refusing {address}: it would listen on every interface. Give 127.0.0.1 or the "
                         "VPN interface's address")
    return address


def hosts(address: str, port: int, names=()) -> set[str]:
    """The Host headers that name the daemon: its address and port, localhost too when it's
    on the loopback, and any other names it's reached by (a VPN's name for the machine).
    In lower case: a host name is compared without regard to case (named)."""
    ip = ipaddress.ip_address(address)
    shown = f"[{address}]" if ip.version == 6 else address
    return {f"{h}:{port}".lower() for h in (shown, *names, *(["localhost"] if ip.is_loopback else []))}


def named(request: Request) -> str:
    """The Host a request names, in lower case: DNS names are case-insensitive, so
    LOCALHOST:7428 names the daemon as localhost:7428 does."""
    return (request.headers.get("host") or "").lower()


def listener(address: str, port: int) -> socket.socket:
    """The socket the daemon listens on, bound and listening here rather than in uvicorn,
    which would only log the error and exit: PortTaken if another process has the port, said
    as the app says it (connect.local); ValueError, in a line, if it can't be had for another
    reason. It listens at once: two sockets with SO_REUSEADDR can both bind a port while
    neither listens, so two users' daemons starting together would both bind, and the
    second fail only in uvicorn's listen."""
    sock = socket.socket(socket.AF_INET6 if ipaddress.ip_address(address).version == 6 else socket.AF_INET)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # as asyncio's own does
    try:
        sock.bind((address, port))
        sock.listen()
    except OSError as e:
        sock.close()
        if e.errno == errno.EADDRINUSE:
            raise PortTaken(features.port_taken(port)) from None
        raise ValueError(f"can't listen on {address} port {port}: {e.strerror}") from None
    return sock


def take_lock(state_dir):
    """The lock that makes this the user's one daemon, held while the returned file is open;
    AlreadyRunning, naming the one that holds it, if another does. It says only its pid
    until it's listening (announce): a client never goes to an address this daemon hasn't
    bound, where something else may be. The user's alone (0600)."""
    fd = os.open(state_dir / LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    os.fchmod(fd, 0o600)
    f = os.fdopen(fd, "r+")
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() < deadline:   # a client looking at it (connect.holder) lets go at once
                time.sleep(0.02)
                continue
            f.seek(0)
            held = f.read().strip()
            f.close()
            raise AlreadyRunning(f"a wheelhouse daemon is already running: {held or 'pid unknown'}") from None
    say(f, f"pid {os.getpid()}")
    return f


def say(lock, text: str) -> None:
    lock.seek(0)
    lock.truncate()
    lock.write(f"{text}\n")
    lock.flush()


def announce(lock, url: str) -> None:
    """The address, in the lock, once the daemon is listening there."""
    say(lock, f"pid {os.getpid()} at {url}")


class Feed:
    """The events, each with a seq one past the last. Seqs start from the clock, in
    milliseconds, so they keep rising across a restart: an id from an earlier daemon is
    older than this one's ring, and its client refetches."""

    def __init__(self, ring: int = RING, start: int | None = None):
        self.seq = int(time.time() * 1000) if start is None else start
        self.ring: deque[dict] = deque(maxlen=ring)
        self.moved = asyncio.Event()   # set, and replaced, at each event
        self.closed = False

    def publish(self, kind: str, sid: str | None = None, ref: str | None = None, **more) -> None:
        self.seq += 1
        event = {"seq": self.seq, "kind": kind, **({"sid": sid} if sid else {}), **({"ref": ref} if ref else {}),
                 **more}
        self.ring.append(event)
        self.moved.set()
        self.moved = asyncio.Event()

    def since(self, last: int | None) -> list[dict] | None:
        """The events after last, or None when the ring doesn't hold them all (or last is
        none, or not one of this daemon's): then the client refetches everything."""
        first = self.ring[0]["seq"] if self.ring else self.seq + 1
        if last is None or not first - 1 <= last <= self.seq:
            return None
        return [e for e in self.ring if e["seq"] > last]

    async def stream(self, last: int | None):
        """A client's events, from after last (its Last-Event-ID). A client that connects
        afresh, or falls behind the ring (reconnecting, or reading slower than events come),
        is told to refetch, at the latest seq, and carries on from there. Ends once closed."""
        while True:
            moved = self.moved
            events = self.since(last)
            if events is None:
                events = [{"seq": self.seq, "kind": "refetch"}]
            for e in events:
                yield {"id": str(e["seq"]), "data": json.dumps(e)}
            last = events[-1]["seq"] if events else last
            if self.closed:
                return
            await moved.wait()

    def close(self) -> None:
        """Every stream ends, once it has sent what it has: the daemon is stopping."""
        self.closed = True
        self.moved.set()


class InboxLog:
    """The inbox's item rows as last served, each stamped with the version it last changed at,
    so a client holding the inbox as of a version is sent what changed since, not every item
    (#385). The version moves only when a row does; the epoch is this daemon's own, so a
    version from an earlier daemon is never taken for one of this one's. A row gone keeps a
    tombstone, up to TOMBSTONES of them: a version from before the oldest let go (floor) is
    answered in full, as is one unknown."""
    TOMBSTONES = 4096

    def __init__(self):
        self.epoch = os.urandom(6).hex()
        self.version = 0
        self.floor = 0   # the oldest version a delta can be answered from
        self.rows: dict[tuple, dict] = {}
        self.changed: dict[tuple, int] = {}   # each row's version when it last changed
        self.removed: dict[tuple, int] = {}   # each row gone, the version it went at, oldest first
        # what the rows were read from (Daemon.inbox_answer): the items mark and each session's name
        # and parked. Unmoved, they aren't read again; moved, only the rows changed since are
        self.mark = None
        self.facts = None   # tutorial.facts as last read, and the mark it was read at (Daemon.tutorial_facts)
        self.lock = threading.Lock()   # held over the read and the diff: one snapshot at a time

    def update(self, rows: list[dict], gone: set[tuple] | None = None) -> None:
        """The rows as read now, compared with the last: one version on, if anything moved.
        Either every row (gone None: one not among them is gone), or only those that may have
        changed since the last read, with the keys gone since (#391)."""
        new = {(r["session_id"], r["ref"]): r for r in rows}
        moved = [key for key, row in new.items() if self.rows.get(key) != row]
        if gone is None:
            gone = self.rows.keys() - new.keys()
        else:
            new = {key: row for key, row in (self.rows | new).items() if key not in gone}
        if moved or gone:
            self.version += 1
            for key in moved:
                self.changed[key] = self.version
                self.removed.pop(key, None)
            for key in gone:
                self.changed.pop(key, None)
                self.removed[key] = self.version
            while len(self.removed) > self.TOMBSTONES:
                self.floor = max(self.floor, self.removed.pop(next(iter(self.removed))))
        self.rows = new

    def since(self, given: str | None) -> tuple[list[dict], list[tuple]] | None:
        """The rows changed and the keys gone since the version given ("epoch:version"), or None
        when it can't be answered from here: none given, another daemon's, too old or unknown."""
        epoch, _, version = (given or "").partition(":")
        if epoch != self.epoch or not version.isdigit() or not self.floor <= int(version) <= self.version:
            return None
        v = int(version)
        return ([self.rows[key] for key, at in self.changed.items() if at > v],
                [key for key, at in self.removed.items() if at > v])


# flag_why: why the coordinator flagged the item for the person (#413, Store.flag), else NULL; a
# flag's change touches the item (store.touch), so a delta carries it
INBOX_ROWS = ("SELECT i.*, s.name AS session_name, s.parked AS session_parked, (SELECT f.why FROM flags f "
              "WHERE f.session_id = i.session_id AND f.ref = i.ref LIMIT 1) AS flag_why FROM items i "
              "JOIN sessions s ON s.id = i.session_id")


def listed(rows) -> list[dict]:
    """Item rows as the inbox serves them (UNLISTED left out)."""
    return [{**{k: v for k, v in dict(r).items() if k not in UNLISTED or (k == "body" and r["kind"] == "pr")},
             "compact_question": r["answer"] == COMPACT_QUESTION, "notes_wait": r["answer"] == NOTES_WAIT}
            for r in rows]


def stamp_of(follower) -> tuple | None:
    """A followed transcript's (size, mtime), or None if it isn't there (yet). The path is
    read once: a conversation read on another thread may let go of it meanwhile
    (Follower.forget)."""
    path = follower.path or follower.find()
    try:
        st = path.stat() if path is not None else None
    except OSError:
        return None
    return None if st is None else (st.st_size, st.st_mtime_ns)


SIOCGIFBRDADDR = 0x8919   # linux/sockios.h: an interface's IPv4 broadcast address
NONLOCAL_BIND = ("/proc/sys/net/ipv4/ip_nonlocal_bind", "/proc/sys/net/ipv6/ip_nonlocal_bind")


def broadcasts() -> set[ipaddress.IPv4Address]:
    """This machine's interfaces' subnet broadcast addresses, which a socket here can bind
    to, though no peer can send from one."""
    found = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            with contextlib.suppress(OSError):
                ifreq = fcntl.ioctl(s.fileno(), SIOCGIFBRDADDR, struct.pack("256s", name.encode()[:15]))
                found.add(ipaddress.IPv4Address(ifreq[20:24]))
    return found


def binds_anything() -> bool:
    """Whether the kernel lets a socket bind to any address, its own or not (ip_nonlocal_bind
    set, for IPv4 or IPv6), so a bind proves nothing."""
    for file in NONLOCAL_BIND:
        with contextlib.suppress(OSError, ValueError):
            if int(open(file).read()) != 0:
                return True
    return False


def own_address(host: str) -> bool:
    """Whether an IP address is one of this machine's own: the loopback, or one a socket
    here can bind to (no other machine's can be). Never one no peer sends from: unspecified
    (0.0.0.0, ::), broadcast (255.255.255.255, a subnet's) or multicast (224.0.0.0/4,
    ff00::/8), all of which bind. The bind proves the address ours only while
    net.ipv4.ip_nonlocal_bind and net.ipv6.ip_nonlocal_bind are 0: if either is 1, every
    address binds, so only the loopback counts (this_machine takes the listen address too)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if (ip.is_unspecified or ip.is_multicast or ip == ipaddress.IPv4Address("255.255.255.255")
            or ip in broadcasts() or binds_anything()):
        return False
    with socket.socket(socket.AF_INET6 if ip.version == 6 else socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, 0))
        except OSError:
            return False
    return True


def this_machine(request: Request) -> bool:
    """Whether the request came from this machine: from the loopback, from the address the
    daemon listens on (an app here joins at the lock's address, a VPN's say, so that's where
    its requests come from), or from any other address of this machine's own."""
    if request.client is None:
        return False
    peer, server = request.client.host, request.scope.get("server")
    return (server is not None and peer == server[0]) or own_address(peer)


class Guard:
    """Every request, before routing (Daemon.check_host): one to a path the daemon doesn't
    serve, or by a method it doesn't take there, is refused for its Host or its token first,
    as any other, so nothing without the token learns which routes there are."""

    def __init__(self, app, daemon: "Daemon"):
        self.app, self.daemon = app, daemon

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            try:
                self.daemon.check_host(Request(scope))
            except Refused as e:
                await refusal(e)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class Lane:
    """One module's threads (served.py): its commands one at a time on a thread of their own,
    and its queries on MODULE_GETS more, so a slow module holds up neither the hub, the
    daemon's own queries nor another module. Counted on the event loop alone."""

    def __init__(self, mid: str):
        self.mid = mid
        self.commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"wheelhouse-{mid}")
        self.queries = ThreadPoolExecutor(max_workers=MODULE_GETS, thread_name_prefix=f"wheelhouse-{mid}-q")
        self.querying = 0
        self.overrun = None   # the command that ran past MODULE_WAIT, while it runs on

    def done_querying(self) -> None:
        self.querying -= 1

    def shutdown(self) -> None:
        self.commands.shutdown(wait=False, cancel_futures=True)
        self.queries.shutdown(wait=False, cancel_futures=True)


async def waited(future):
    """A module's call, waited on MODULE_WAIT seconds, then 504 while it carries on."""
    try:
        return await asyncio.wait_for(asyncio.shield(future), MODULE_WAIT)
    except TimeoutError:
        raise Refused(504, f"the module took longer than {MODULE_WAIT:g} s and carries on: sent again "
                      "with another Idempotency-Key, it may be done twice") from None


def done_json(done: Done) -> dict:
    return {"ok": done.ok, "notices": [{"text": e.text, "severity": e.severity} for e in done.notices],
            "denied": done.denied, **({"sid": done.sid} if done.sid else {})}


TOUR_PLACE = re.compile(r"(tour|topup):[a-z-]+")   # a tour's place, as tour.Tour.where gives it


def text(body: dict, key: str, required: bool = True) -> str | None:
    value = body.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise Refused(400, f"{key} must be a string")
    return value


class Daemon:
    """The hub, its routes and its feed. The event loop only serves: the hub runs on a
    thread of its own (on_hub), its tick, its commands and its callbacks one at a time, as
    it runs on the TUI's loop, and the queries that read the store or the disk run on
    starlette's threads. So a slow disk or a locked database never holds up /sessions,
    which serves the view the hub's thread last made, nor the event streams' pings.
    inline: the hub's own background work runs in the call that starts it, as in a test;
    otherwise on worker threads, its callbacks back on the hub's thread."""

    def __init__(self, store: Store, allowed: set[str], token: str, inline: bool = False,
                 ticks: bool = True, sdk: bool | None = None, coordinate: bool = False):
        fingerprint.code()   # the code as loaded, for /hello: asked before anything can change it
        # sdk: SDK mode (features.py), else features.sdk_enabled(): it gates every session the hub creates
        self.hub = Hub(store, sdk=sdk, **({} if inline else {"spawn": self.spawn, "post": self.post}))
        if gone := steps.prune_handoffs():   # said once, in the daemon's log
            print(f"wheelhouse daemon: removed {gone} handoff(s) untouched for {steps.HANDOFF_DAYS} days",
                  file=sys.stderr, flush=True)
        self.store, self.allowed = store, allowed
        self.token = token   # the shared secret every request must carry (auth.py)
        self.stop = None   # how /shutdown stops it: the server's, once serving
        self.ticks = ticks   # whether it ticks by itself: not when a test ticks it
        # whether each tick starts a coordinator when there is none, in SDK mode (#420,
        # Hub.keep_coordinator): the daemon main runs does; a test's only if it asks
        self.coordinate = coordinate
        self.agent_lock = threading.Lock()   # the subagent conversations followed, by one request at a time
        self.feed = Feed()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wheelhouse")
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wheelhouse-hub")
        self.lanes: dict[str, Lane] = {}   # each module's own threads (Lane), made as it's first called
        self.loop_thread: int | None = None
        # a connection of its own, only to read the marks, outside the store's lock: they move
        # with every commit made by any connection, the hosts', the MCP servers' and the hub's
        self.watch = sqlite3.connect(store.path, isolation_level=None, check_same_thread=False)
        self.marked: dict = {}                      # the marks as last published
        self.inbox_log = InboxLog()   # the inbox's rows as last served, versioned, for deltas (#385)
        self.shown: dict[str, str] = {}   # each session's status as last published
        self.grown: dict[str, tuple | None] = {}   # each followed transcript's (size, mtime) at the last tick
        self.stopping = False   # a /shutdown has been taken: the next is told so
        self.view: list[dict] = []        # /sessions, as the hub's thread last made it
        self.unkept: dict[str, dict] = {}  # answers the store couldn't keep: kept here till a tick can
        self.reading: dict[str, threading.Lock] = {}   # each session's transcript, read by one request at a time
        self.hub.listen(self.heard)
        self.served = served.serve(self.hub)   # the modules' routes and doc roots (.plan/modules.md)
        self.app = Starlette(routes=[
            Route("/sessions", self.query(self.sessions, run=None)),
            Route("/sessions", self.command(self.new_session), methods=["POST"]),
            Route("/sessions/{sid}/conversation", self.query(self.conversation)),
            Route("/sessions/{sid}/fork", self.query(
                lambda request: dataclasses.asdict(self.hub.fork_plan(request.path_params["sid"])))),
            Route("/sessions/{sid}/info", self.query(lambda request: self.hub.session_info(request.path_params["sid"]))),
            Route("/sessions/{sid}/shell-dir", self.query(
                lambda request: list(self.hub.shell_dir(request.path_params["sid"])))),
            Route("/sessions/{sid}/{action}", self.command(self.session_command), methods=["POST"]),
            Route("/dispatch", self.command(lambda request, body: self.hub.send_all()), methods=["POST"]),
            Route("/shell", self.command(self.open_shell), methods=["POST"]),
            Route("/items", self.query(self.items)),
            Route("/items/{sid}/{ref}/thread", self.query(self.thread)),
            Route("/items/{sid}/{ref}/permission", self.command(self.permission), methods=["POST"]),
            Route("/items/{sid}/{ref}/close", self.command(self.close), methods=["POST"]),
            Route("/items/{sid}/{ref}/pin", self.command(self.pin), methods=["POST"]),
            Route("/items/{sid}/{ref}/run", self.command(self.run_command), methods=["POST"]),
            Route("/items/{sid}/{ref}/notes-wait", self.command(
                lambda request, body: self.hub.notes_wait(request.path_params["sid"], request.path_params["ref"],
                                                          bool(body.get("abort")))), methods=["POST"]),
            Route("/items/{sid}/{ref}/delete-family", self.command(
                lambda request, body: self.hub.delete_family(request.path_params["sid"], request.path_params["ref"])),
                methods=["POST"]),
            Route("/order/items", self.command(self.order_items), methods=["POST"]),
            Route("/order/sessions", self.command(self.order_sessions), methods=["POST"]),
            Route("/fs", self.query(self.folders)),
            Route("/models", self.query(lambda request: models.catalogue())),   # reads the store's catalogue
            Route("/events", self.events),
            # what the TUI needs beyond the sketch (phase 2c)
            Route("/hello", self.query(self.hello, run=None)),
            Route("/inbox", self.query(self.inbox)),
            Route("/usage", self.query(self.usage, run=None)),
            Route("/settings", self.query(self.settings)),
            Route("/settings", self.command(self.set_setting), methods=["POST"]),
            Route("/settings/steps", self.query(lambda request: self.hub.steps_table())),
            Route("/settings/steps/choose", self.command(self.choose_steps), methods=["POST"]),
            Route("/settings/steps/{event}", self.command(self.set_step), methods=["POST"]),
            Route("/adoptable", self.query(lambda request: [vars(c) for c in self.hub.adoptable()])),
            Route("/adoptable/{id}/running", self.query(
                lambda request: {"pid": liveness.running_pid(request.path_params["id"])})),
            Route("/adopt", self.command(self.adopt), methods=["POST"]),
            Route("/relaunch-all", self.command(self.relaunch_all), methods=["POST"]),
            Route("/items/{sid}/{ref}/conversation", self.query(self.agent_conversation)),
            Route("/items/{sid}/{ref}/document", self.query(self.document)),
            Route("/items/{sid}/{ref}/seen", self.command(
                lambda request, body: Done(self.hub.mark_seen(request.path_params["sid"], request.path_params["ref"]))),
                methods=["POST"]),
            Route("/messages/{id:int}/unqueue", self.command(
                lambda request, body: {"text": self.hub.unqueue(request.path_params["id"])}), methods=["POST"]),
            Route("/tutorial/offer", self.command(self.answer_offer), methods=["POST"]),
            Route("/tour/seen", self.command(self.tour_seen), methods=["POST"]),
            Route("/tour/at", self.command(self.tour_at), methods=["POST"]),
            Route("/away", self.query(lambda request: self.hub.away())),
            Route("/away/input", self.command(self.note_input), methods=["POST"]),
            Route("/shutdown", self.command(self.shutdown_requested), methods=["POST"]),
            # the modules' (served.py): a doc under a doc root, and each module's own routes
            Route("/docs", self.query(self.doc)),
            Route("/docs/write", self.command(self.write_doc), methods=["POST"]),
            Route("/docs/grant", self.command(self.grant_doc), methods=["POST"]),
            Route("/m/{mid}/{rest:path}", self.query(self.module_query, run=self.module_run)),
            Route("/m/{mid}/{rest:path}", self.command(self.module_command, hub=False), methods=["POST"]),
        ], middleware=[Middleware(Guard, daemon=self)], lifespan=self.lifespan)

    # the hub's work and what it says

    def spawn(self, work, group: str) -> None:
        self.pool.submit(work)

    def post(self, callback) -> bool:
        """From a worker thread: the hub's callback, on the hub's thread. One that fails is
        said on stderr, with its traceback, as nothing awaits it. False if the daemon is
        stopping, so it never runs."""
        def run():
            try:
                callback()
            except Exception as e:
                print(f"wheelhouse daemon: a callback failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                traceback.print_exc()
        try:
            self.worker.submit(run)
        except RuntimeError:   # shut down: the daemon is stopping
            return False
        return True

    async def on_hub(self, work, *args):
        """work(*args) on the hub's thread, awaited."""
        if self.loop is None:   # a test's loop: the lifespan, which takes it, isn't run
            self.loop, self.loop_thread = asyncio.get_running_loop(), threading.get_ident()
        return await self.loop.run_in_executor(self.worker, functools.partial(work, *args))

    def publish(self, kind: str, sid: str | None = None, ref: str | None = None, **more) -> None:
        """An event, from any thread: the feed is the event loop's."""
        if self.loop is None or threading.get_ident() == self.loop_thread:
            self.feed.publish(kind, sid, ref, **more)
        else:
            with contextlib.suppress(RuntimeError):   # the loop has closed: the daemon is stopping
                self.loop.call_soon_threadsafe(functools.partial(self.feed.publish, kind, sid, ref, **more))

    def heard(self, event: Event) -> None:
        """What the hub says by itself, to every client: a notice as it is, and a transcript
        read that brought something as that session's conversation and stats (its context
        size) moving. Said even if the tick has said the conversation for the same change:
        a client may refetch once more, but none misses one."""
        if event.kind == "notice":
            self.publish("notice", event.sid, text=event.text, severity=event.severity,
                         **({"made": event.made} if event.made else {}))
        elif event.kind == "landed":
            self.view = self.session_views()   # its context size
            self.publish("conversation", event.sid)
            self.publish("stats", event.sid)

    def tick(self) -> None:
        """The hub's refresh, as the TUI's tick has it, then what moved."""
        self.keep_answers()
        hub, seen = self.hub, self.marks()   # before the refresh: see publish_moved
        if self.coordinate:   # before the refresh, so the one started is listed by this tick
            hub.keep_coordinator()
        hub.refresh()
        hub.read_contexts()
        hub.keep_warm()
        hub.digest_coordinator()
        hub.tell_permissions()
        hub.tell_context()
        hub.watch_agents()
        hub.fetch_usage()
        hub.finish_relaunches()
        self.publish_moved(seen)
        self.publish_grown()

    def keep_answers(self) -> None:
        """The answers the store couldn't keep when given, kept now if it can: until then a
        retry is answered from memory, so only a restart meanwhile could do one twice."""
        for key, answer in list(self.unkept.items()):
            try:
                self.store.answer(key, **answer)
            except sqlite3.Error:
                return
            del self.unkept[key]

    def marks(self) -> dict:
        """Each marked table's count of writes (store.MARKED), as the triggers keep it."""
        return dict(self.watch.execute("SELECT kind, n FROM marks"))

    def publish_moved(self, marks: dict) -> None:
        """What has moved since last published: each kind whose mark has, and the status each
        session shows, which liveness and Relaunch change with no write. The sessions' mark
        is the rows the hub's refresh read, as /sessions serves them, but for heartbeat_at, so
        a host's heartbeat moves nothing. The tables' marks are read before that refresh: a
        write after them moves them again, for the next tick, and a client refetching on an
        event never gets the rows from before it."""
        rows = {s["id"]: s for s in self.hub.sessions}
        self.forget_gone()
        now = {**marks, "sessions": {sid: {**dict(s), "heartbeat_at": None} for sid, s in rows.items()},
               "listed": {sid: (s["name"], s["parked"]) for sid, s in rows.items()},
               "named": {sid: (s["name"], s["cwd"], runner(s), s["shell"]) for sid, s in rows.items()}}
        moved = set().union(*(MOVES[kind] for kind in now if now[kind] != self.marked.get(kind)))
        self.marked = now
        self.view = self.session_views()
        for kind in STORE_KINDS:
            if kind in moved:
                self.publish(kind)
        shown = {sid: self.hub.shown_status(sid) for sid in self.hub.by_id}
        for sid in shown.keys() & self.shown.keys():
            if shown[sid] != self.shown[sid]:
                self.publish("sessions", sid)
        self.shown = shown

    def publish_grown(self) -> None:
        """A conversation a client has asked for, its transcript changed since the last tick:
        "conversation", to every client, whichever has fetched it since. The context reads
        say so only for a turn with usage, and a transcript grows with tool results, notices
        and a reply streamed in place too, which a TUI in process saw at its next read. One
        asked for before its transcript existed (a new session's) is looked for each time
        until it does: cheap, one listing of the projects dir and one stat per project in it
        (stamp_of)."""
        for sid, follower in list(self.hub.followers.items()):
            stamp = stamp_of(follower)
            s = self.hub.by_id.get(sid)
            # its crew's excerpts come due as time passes (#244), shown on the overlay (#324), and each stage adds its line
            if s is not None and compacting_now(s):
                stamp = (stamp, tuple(compaction_entries(self.hub.store.stages(sid), True)))
            if stamp is not None and stamp != self.grown.get(sid):
                self.publish("conversation", sid)
            self.grown[sid] = stamp
        for sid in self.grown.keys() - self.hub.followers.keys():
            del self.grown[sid]

    def forget_gone(self) -> None:
        """The transcripts followed for sessions gone, let go: those the last refresh no
        longer found and the store hasn't either, so not one created since that refresh.
        A conversation asked for one again finds it gone before following it again. One
        being read is left to the next refresh, its lock held while it is let go."""
        missing = (self.hub.followers.keys() | self.reading.keys()) - self.hub.by_id.keys()
        for sid in [sid for sid in missing if self.hub.store.session(sid) is None]:
            lock = self.reading.get(sid)
            if lock is None or lock.acquire(blocking=False):
                self.hub.followers.pop(sid, None)
                self.reading.pop(sid, None)
                if lock is not None:
                    lock.release()

    async def ticking(self) -> None:
        """A tick every TICK seconds. One that fails (the database locked, a session ending
        mid-tick) is said on stderr, its traceback the first time, and the next goes on."""
        last = None
        while True:
            try:
                await self.on_hub(self.tick)
            except Exception as e:
                said = f"{type(e).__name__}: {e}"
                print(f"wheelhouse daemon: a tick failed: {said}", file=sys.stderr, flush=True)
                if said != last:
                    traceback.print_exc()
                last = said
            await asyncio.sleep(TICK)

    @contextlib.asynccontextmanager
    async def lifespan(self, app):
        self.loop, self.loop_thread = asyncio.get_running_loop(), threading.get_ident()
        task = asyncio.create_task(self.ticking() if self.ticks else asyncio.sleep(0))
        try:
            yield
        finally:
            self.feed.close()
            task.cancel()
            with contextlib.suppress(Exception):   # the answers the store couldn't keep, kept now if it can
                self.worker.submit(self.keep_answers).result(timeout=2)
            self.shutdown()

    def shutdown(self) -> None:
        self.hub.stop_usage()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.worker.shutdown(wait=False, cancel_futures=True)
        for lane in self.lanes.values():
            lane.shutdown()
        self.hub.drop_pending_forks()   # a forked callback just cancelled never runs

    # requests

    def check_host(self, request: Request) -> None:
        """Every request, before anything else (Guard): it names the daemon (D47), so a page rebound
        by DNS learns nothing, then it carries the token (a 401 if not)."""
        if named(request) not in self.allowed:
            raise Refused(421, "this daemon isn't reached by that name")
        if not auth.matches(request.headers.get("authorization"), self.token):
            raise Refused(401, "this daemon needs its token: claude-wheelhouse token prints it",
                          {"WWW-Authenticate": auth.SCHEME})

    def query(self, handler, run=run_in_threadpool):
        """A GET: handler(request), run on starlette's threads by default (it reads the store
        or the disk), on the hub's (on_hub), or on the event loop (None: memory only)."""
        async def endpoint(request: Request) -> Response:
            try:
                return JSONResponse(handler(request) if run is None else await run(handler, request))
            except Exception as e:
                return refusal(e)
        return endpoint

    def lane(self, mid: str) -> "Lane":
        """A module's threads; KeyError (404) for a module serving no routes, so a path names
        no lane into being."""
        if mid not in self.served.routes:
            raise KeyError(f"no module {mid} serving routes")
        if mid not in self.lanes:
            self.lanes[mid] = Lane(mid)
        return self.lanes[mid]

    async def module_run(self, handler, request: Request):
        """A module's GET on its own few threads (Lane), never starlette's, which the daemon's
        own queries share: 503 while MODULE_GETS are under way, 504 past MODULE_WAIT."""
        lane = self.lane(request.path_params["mid"])
        if lane.querying >= MODULE_GETS:
            raise Refused(503, BUSY.format(mid=lane.mid, why=f"{MODULE_GETS} of its queries are under way"))
        lane.querying += 1
        future = asyncio.get_running_loop().run_in_executor(lane.queries, handler, request)
        future.add_done_callback(lambda f: lane.done_querying())
        return await waited(future)

    async def module_carry_out(self, handler, request: Request, key: str, raw: bytes) -> Response:
        """A module's POST on its own thread (Lane), one at a time, so an Idempotency-Key sent
        twice is still done once: refused 503 at once while one has run past MODULE_WAIT,
        rather than queued behind it."""
        lane = self.lane(request.path_params["mid"])
        if lane.overrun is not None and not lane.overrun.done():
            raise Refused(503, BUSY.format(mid=lane.mid, why="a command of its own is still running"))
        future = asyncio.get_running_loop().run_in_executor(
            lane.commands, functools.partial(self.carry_out, handler, request, key, raw, False))
        try:
            return await waited(future)
        except Refused:
            lane.overrun = future
            raise

    def command(self, handler, hub: bool = True):
        """A POST: from a client, not another site's page; with an Idempotency-Key, whose
        answer is kept, so the same request sent again is answered the same and done once.
        What it moved is published at once, not at the next tick, and the rows /sessions
        serves are read again first, so a client refetching on that event sees it."""
        async def endpoint(request: Request) -> Response:
            try:
                origin = request.headers.get("origin")
                if origin is not None and origin.lower() not in {f"http://{h}" for h in self.allowed}:
                    raise Refused(403, "requests from another site's page are refused")
                key = request.headers.get("idempotency-key")
                if not key:
                    raise Refused(400, "every command needs an Idempotency-Key")
                raw = await request.body()
                if not hub:   # a module's: on its own thread, so a slow one never holds up the hub
                    return await self.module_carry_out(handler, request, key, raw)
                response = await self.on_hub(self.carry_out, handler, request, key, raw)
                since = request.headers.get("x-inbox-since")
                if since is None or response.status_code != 200:
                    return response
                try:
                    return await run_in_threadpool(self.with_inbox, response, since)
                except Exception:   # done all the same: answered without, the client fetches the inbox itself
                    return response
            except ClientDisconnect:   # gone before it sent the body: nothing done, nobody to tell
                return Response(status_code=499)
            except Exception as e:
                return refusal(e)
        return endpoint

    def with_inbox(self, response: Response, since: str) -> Response:
        """A command's answer with the inbox as it left it, since the version the client holds
        (X-Inbox-Since), so the client shows what the command changed without fetching it (#385).
        Read after the command, not kept with its answer: a retry's is read afresh."""
        answer = json.loads(response.body)
        if not isinstance(answer, dict):
            return response
        return JSONResponse({**answer, "inbox": self.inbox_answer(since)}, headers={
            k: v for k, v in response.headers.items() if k.lower() == "idempotent-replayed"})

    def carry_out(self, handler, request: Request, key: str, raw: bytes, hub: bool = True) -> Response:
        """A command, on the hub's thread: one at a time, so the same key sent twice at once
        is still done once. One that fails unexpectedly (the database locked) is kept if and
        only if it wrote anything first (store.written): a retry then gets the same 500 rather
        than act twice; one that wrote nothing escapes unkept, so a retry tries again. hub
        False: a module's (served.py), on the modules' own thread, its answer always kept, and
        nothing of the hub's refreshed or published."""
        query = f"?{request.url.query}" if request.url.query else ""
        fingerprint = hashlib.sha256(f"{request.url.path}{query}\n".encode() + raw).hexdigest()
        if (kept := self.unkept.get(key) or self.store.answered(key)) is not None:
            if kept["fingerprint"] != fingerprint:
                return refusal(Refused(422, "that Idempotency-Key was used for another request"))
            return Response(kept["body"], kept["status"], media_type="application/json",
                            headers={"Idempotent-Replayed": "true"})
        wrote = self.store.written()
        try:
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                raise Refused(400, "the body must be a JSON object")
            done = handler(request, body)
            response = JSONResponse(done_json(done) if isinstance(done, Done) else done)
        except json.JSONDecodeError:
            response = refusal(Refused(400, "the body isn't JSON"))
        except ANSWERED as e:
            response = refusal(e)
        except Exception as e:
            if hub and self.store.written() == wrote:   # a module's is kept: it writes no store
                raise
            response = refusal(e)
        answer = {"fingerprint": fingerprint, "status": response.status_code, "body": response.body.decode()}
        try:
            self.store.answer(key, **answer)
        except sqlite3.Error as e:   # done, so kept all the same: a retry mustn't do it again
            print(f"wheelhouse daemon: couldn't keep the answer to {key} ({e}): kept in memory meanwhile",
                  file=sys.stderr, flush=True)
            self.unkept[key] = answer
        if hub:   # a module's moves nothing of the hub's
            seen = self.marks()
            self.hub.refresh()   # what /sessions serves has the command's change before it's published
            self.publish_moved(seen)
        return response

    async def events(self, request: Request) -> Response:
        last = request.headers.get("last-event-id")
        return EventSourceResponse(self.feed.stream(int(last) if last and last.isdigit() else None), ping=PING)

    # queries

    def session_view(self, s) -> dict:
        sid = s["id"]
        follower = self.hub.contexts.get(sid)
        snap = transcript_usage.current(follower.snap, host_context(s)) if follower and follower.ready else None
        running = follower.snap if follower and follower.ready else None
        return {**{k: s[k] for k in s.keys() if k != "mcp_asks"},   # a pasted sign-in code stays on this machine
                "status": self.hub.shown_status(sid), "liveness": self.hub.statuses.get(sid, "dead"),
                "model_state": self.hub.model_state(s), "mode": mode(s), "busy": self.hub.busy(sid),
                "running_model": running and running.model, "running_effort": running and running.effort,
                "stale": self.hub.stale(sid), "sends_now": self.hub.sends_now(sid),
                "compact_first": self.hub.compact_first(sid), "compacting": sid in self.hub.compacting,
                "warm": self.hub.warm(sid),
                "cache_expires": self.hub.cache_expires(sid),
                "context": {"tokens": snap.context, "window": snap.window, "estimate": snap.estimate}
                if snap and snap.context else None}

    def session_views(self) -> list[dict]:
        """Every session as the hub's last refresh read it: on the hub's thread."""
        return [self.session_view(s) for s in self.hub.sessions]

    def sessions(self, request: Request) -> list[dict]:
        return self.view

    def conversation(self, request: Request) -> list[dict]:
        """On starlette's threads, as it reads the transcript: the hub's followers are only
        this query's, each session's read by one request at a time. One that finds a read
        under way waits for it up to READ_WAIT, then reads for itself, so a client refetching
        on an event never gets the blocks from before it; past that, 503, so a hung
        transcript holds each of starlette's threads for READ_WAIT at most. older: how many
        pages before its last the client has scrolled back to (#347)."""
        sid = request.path_params["sid"]
        try:
            older = min(transcript.MAX_OLDER, max(0, int(request.query_params.get("older", 0))))
        except ValueError:
            raise Refused(400, "older must be a number of pages") from None
        lock = self.reading.setdefault(sid, threading.Lock())
        if not lock.acquire(timeout=READ_WAIT):
            raise Refused(503, "this conversation is being read: try again shortly", {"Retry-After": "1"})
        try:
            blocks = self.hub.conversation(sid, older)
        finally:
            lock.release()
        if blocks is None:
            raise SessionGone(sid)
        return [{"who": who, "text": markdown} for who, markdown in blocks]

    def items(self, request: Request) -> list[dict]:
        """The inbox, or a session's (sid), ranked as the TUI ranks it, but for the item a
        client holds where it was (its own): finished ones only if asked for (finished)."""
        sid = request.query_params.get("sid") or None
        if sid:
            self.hub.row(sid)
        finished = request.query_params.get("finished", "").lower() in ("1", "true", "yes")
        processing = self.store.processing()
        queued = {(m["session_id"], m["item_ref"]) for m in self.store.drafts()}
        awaiting = self.store.awaiting()
        busy = queued | awaiting
        out = []
        for it in sorted(self.store.items(sid), key=lambda it: inbox_rank(it, processing, busy)):
            key, where = (it["session_id"], it["ref"]), standing(it, busy)
            if finished or where != "finished":
                row = {k: v for k, v in dict(it).items() if k not in STORE_ONLY}
                out.append({**row, "standing": where, "queued": key in queued,
                            "processing": key in processing, "awaiting": key in awaiting})
        return out

    def item(self, sid: str, ref: str):
        item = self.store.item(sid, ref)
        if item is None:
            self.hub.row(sid)   # SessionGone if that's why
            raise KeyError(f"no item {ref} in this session")
        return item

    def thread(self, request: Request) -> dict:
        sid, ref = request.path_params["sid"], request.path_params["ref"]
        item = self.item(sid, ref)
        row = {k: v for k, v in dict(item).items() if k not in STORE_ONLY}
        return {"item": row, "messages": [dict(m) for m in self.store.thread(sid, ref)]}

    def folders(self, request: Request) -> dict:
        """A directory's folders, for the New session picker: hidden ones left out, but for
        .worktrees, as the TUI's picker has them."""
        path = os.path.abspath(os.path.expanduser(request.query_params.get("path") or "~"))
        if not os.path.isdir(path):
            raise KeyError(f"no directory {path}")
        try:
            names = sorted(e.name for e in os.scandir(path)
                           if e.is_dir() and (not e.name.startswith(".") or e.name == ".worktrees"))
        except OSError as e:
            raise Refused(403, f"can't list {path}: {e.strerror}") from None
        return {"path": path, "parent": os.path.dirname(path), "dirs": names}

    def hello(self, request: Request) -> dict:
        """Which daemon this is, for a client deciding whether to join it: its API, its code
        as loaded (another from the same package path is older code: restart it), its pid,
        and whether its first tick has made /sessions."""
        return {"api": fingerprint.API, "code": fingerprint.code(), "package": str(fingerprint.PACKAGE),
                "pid": os.getpid(), "ready": bool(self.marked)}

    def inbox(self, request: Request) -> dict:
        """What the TUI's item list is painted from, all at once so it agrees with itself:
        every item (but its body, which its thread brings), with its session's name and
        whether it's parked, so a client filters it as the store would (store.items); what's
        processing, awaiting and drafted, by session and ref (a draft's ref None for a
        general message); what the tour waits on (tutorial.facts) and what it offers (tutorial.state); and whether SDK mode is on (features.py), which
        the TUI's SDK-only controls follow. The ranking is the client's own.

        Stamped with the items' version (InboxLog: epoch and version). Given since, the version
        a client holds, only the items changed since and the keys of those gone are sent
        (delta), unless the log can't answer from there: then every item, as with none (#385)."""
        return self.inbox_answer(request.query_params.get("since"))

    def inbox_answer(self, since: str | None) -> dict:
        log = self.inbox_log
        with log.lock:
            with self.store.snapshot() as db:
                # what the rows are read from, in the same snapshot as they are: the items mark
                # (store.MARKED), moved by any write, and each session's name and parked
                n = db.execute("SELECT n FROM marks WHERE kind = 'items'").fetchone()[0]
                sessions = {sid: (name, parked)
                            for sid, name, parked in db.execute("SELECT id, name, parked FROM sessions")}
                if log.mark is None or n < log.mark[0]:   # a first read, or a mark gone back (a database swapped)
                    log.update(listed(db.execute(INBOX_ROWS + " ORDER BY i.id")))
                elif (n, sessions) != log.mark:
                    # the rows stamped since (store items_marked_*), and every row of a session renamed,
                    # parked, new or gone. Then the keys gone, read only when the rows left don't number
                    # those held and those just read: a delete has no stamp
                    was = log.mark[1]
                    moved = [sid for sid in sessions.keys() | was.keys() if sessions.get(sid) != was.get(sid)]
                    rows = listed(db.execute(INBOX_ROWS + f" WHERE i.changed > ? OR i.session_id IN "
                                             f"({','.join('?' * len(moved))}) ORDER BY i.id", (log.mark[0], *moved)))
                    held = log.rows.keys() | {(r["session_id"], r["ref"]) for r in rows}
                    gone = set()
                    if db.execute(f"SELECT count(*) FROM ({INBOX_ROWS})").fetchone()[0] != len(held):
                        now = {tuple(r) for r in db.execute("SELECT i.session_id, i.ref FROM items i "
                                                            "JOIN sessions s ON s.id = i.session_id")}
                        gone = held - now
                        if now - held:   # a row no stamp accounts for: read every row again
                            rows, gone = listed(db.execute(INBOX_ROWS + " ORDER BY i.id")), None
                    log.update(rows, gone)
                log.mark = (n, sessions)
                facts = self.tutorial_facts(db, n)
            delta = log.since(since)
            stamp = {"epoch": log.epoch, "version": log.version}
            if delta is None:
                stamp["items"] = sorted(log.rows.values(), key=lambda r: r["id"])   # id order, as client.merged says
            else:
                stamp.update(delta=True, since=int(since.partition(":")[2]), items=delta[0],
                             removed=[list(key) for key in delta[1]])
        return {**stamp, "processing": sorted(self.store.processing()), "awaiting": sorted(self.store.awaiting()),
                "drafts": [{"id": m["id"], "session_id": m["session_id"], "item_ref": m["item_ref"]}
                           for m in self.store.drafts()],
                "tutorial": {"facts": facts, "dir": str(tutorial.tutorial_dir(self.store)),
                             "offer": (tour := tutorial.state(self.store))["offer"], "tour": tour},
                "sdk": self.hub.sdk, "usage_mode": self.hub.usage_probe.mode}

    def tutorial_facts(self, db, items: int) -> dict | None:
        """tutorial.facts, read again only when what it reads has moved: which session is the
        tutorial's, and the items and messages marks (store.MARKED), as its items and messages
        are all it reads of it. Called inside inbox_answer's snapshot, with the items mark read there."""
        log = self.inbox_log
        mark = (items, db.execute("SELECT n FROM marks WHERE kind = 'messages'").fetchone()[0],
                tutorial.session_id(self.store))
        if log.facts is None or log.facts[0] != mark:
            log.facts = (mark, tutorial.facts(self.store))
        return log.facts[1]

    def usage(self, request: Request) -> dict:
        """The account's plan usage, as the hub last read it: {kind: [percent, resets at]}
        and when each was read, {kind: read at}, all UTC epoch seconds (plan_usage.AccountUsage)."""
        u = self.hub.usage
        return {"limits": {k: list(v) for k, v in u.limits.items()}, "read": u.read, "failed": u.failed}

    def settings(self, request: Request) -> dict:
        """The TUI's kept layout (layout.*: splitter sizes, sorts, slots), and the modules
        switched off (api.DISABLED), which it reads at start: no other setting."""
        return dict(self.store._all("SELECT key, value FROM settings WHERE substr(key, 1, ?) = ? OR key = ?",
                                    (len(LAYOUT), LAYOUT, api.DISABLED)))

    def agent_conversation(self, request: Request) -> list[dict] | None:
        """A subagent item's own conversation, read now (Hub.agent_conversation), on
        starlette's threads, its followers by one request at a time: None if the item isn't
        a subagent's."""
        sid, ref = request.path_params["sid"], request.path_params["ref"]
        self.item(sid, ref)
        with self.agent_lock:
            blocks = self.hub.agent_conversation(sid, ref)
        return None if blocks is None else [{"who": who, "text": markdown} for who, markdown in blocks]

    def document(self, request: Request) -> dict | None:
        """A doc item's file, as Hub.document reads it; {"same": true} if its stamp is still
        the one the client has (?have=), so a doc followed each second isn't sent each time.
        None if the item isn't a doc."""
        sid, ref = request.path_params["sid"], request.path_params["ref"]
        self.item(sid, ref)
        with self.agent_lock:
            doc = self.hub.document(sid, ref)
        if doc is not None and doc["stamp"] == request.query_params.get("have"):
            return {"same": True}
        return doc

    def doc(self, request: Request) -> dict:
        """A doc under a module's doc root (docroots.read: ?path=, absolute), or {"same": true}
        if its stamp is still ?have=; 403 for any other path, resolved first, so neither ..
        nor a symlink reaches outside."""
        try:
            return self.served.read(text(dict(request.query_params), "path"), request.query_params.get("have"),
                                    sorted(self.hub.granted))
        except docroots.Outside as e:
            raise Refused(403, str(e)) from None

    def grant_doc(self, request: Request, body: dict) -> dict:
        """A doc editor opened on a doc item ({sid, ref}, Hub.grant_doc): its file still read
        and saved here once the item has gone with its session (#293). 404 for no such doc."""
        try:
            return self.hub.grant_doc(text(body, "sid"), text(body, "ref"))
        except KeyError as e:
            raise Refused(404, e.args[0]) from None

    def write_doc(self, request: Request, body: dict) -> dict:
        """The doc editor's save (docroots.write): {path, text, mtime_ns, force} to a doc item's
        file or under a module's doc root. 409 with the file's mtime_ns and text if it changed
        since mtime_ns, 404 if it has gone, 403 for a path outside, or a write the filesystem
        refuses, saying the path and why."""
        mtime_ns, force = body.get("mtime_ns"), body.get("force", False)
        if mtime_ns is not None and (not isinstance(mtime_ns, int) or isinstance(mtime_ns, bool)):
            raise Refused(400, "mtime_ns must be an integer or null")
        if not isinstance(force, bool):
            raise Refused(400, "force must be true or false")
        try:
            return docroots.write(text(body, "path"), text(body, "text"), mtime_ns, self.served.doc_roots(),
                                  self.hub.doc_files(), force)
        except docroots.Conflict as e:
            raise Refused(409, str(e), extra={"mtime_ns": e.mtime_ns, "stamp": e.stamp, "text": e.text}) from None
        except docroots.Gone as e:
            raise Refused(404, str(e)) from None
        except (docroots.Outside, docroots.Unwritable) as e:
            raise Refused(403, str(e)) from None

    def module_query(self, request: Request):
        p = request.path_params
        return self.served.dispatch(p["mid"], "GET", p["rest"], request.query_params, None)

    # commands

    def module_command(self, request: Request, body: dict):
        p = request.path_params
        return self.served.dispatch(p["mid"], "POST", p["rest"], request.query_params, body)

    def set_setting(self, request: Request, body: dict) -> Done:
        """A splitter size kept, or with value null its default put back."""
        key, value = text(body, "key"), text(body, "value", False)
        if not key.startswith(LAYOUT):
            raise Refused(400, f"only {LAYOUT} settings are a client's")
        if value is None:
            self.store.clear_setting(key)
        else:
            self.store.set_setting(key, value)
        return Done()

    def set_step(self, request: Request, body: dict) -> Done:
        """A session step's switch, {"switch", "on": true, false or null for its default}."""
        on = body.get("on")
        if on is not None and not isinstance(on, bool):
            raise Refused(400, "on must be true, false or null")
        try:
            return self.hub.set_step(request.path_params["event"], text(body, "switch"), on)
        except ValueError as e:
            raise Refused(400, str(e)) from None

    def choose_steps(self, request: Request, body: dict) -> Done:
        """The first-press dialog's ticks, {"ticks": {name: bool}}."""
        ticks = body.get("ticks")
        if not isinstance(ticks, dict) or not all(isinstance(v, bool) for v in ticks.values()):
            raise Refused(400, "ticks must map each offered name to true or false")
        return self.hub.choose_steps(ticks)

    def no_remote_tab(self, request: Request, runner: str) -> None:
        """A tab opens on this machine's screen, where nobody on another machine sees it: so
        another machine's request known to open one is refused (403) before anything is
        done (New session's tab, the tutorial, Shell). Where a session comes back (Relaunch,
        Relaunch all, Adopt) the hub refuses as its runner resolves (launch.open_session)."""
        if runner == "tab" and not this_machine(request):
            why = "SDK mode is off" if not self.hub.sdk else "it would open in a tab"
            raise Refused(403, f"{why}: this wheelhouse doesn't start sessions remotely")

    def remote_needs_sdk(self, request: Request) -> None:
        """Out of SDK mode every session comes back in a tab, so another machine can bring
        none back: said at once (403), before anything is done. In SDK mode the hub decides
        each, where the runner resolves (launch.open_session, may_tab)."""
        if not self.hub.sdk:
            self.no_remote_tab(request, "tab")

    def adopt(self, request: Request, body: dict) -> Done:
        """A session on disk brought in, by its id, as Adopt offered it: one gone from the
        offer meanwhile (adopted elsewhere, or too old) isn't there."""
        want = text(body, "id")
        found = next((c for c in self.hub.adoptable() if c.id == want), None)
        if found is None:
            raise KeyError(f"no session {want} to adopt")
        self.remote_needs_sdk(request)
        return self.hub.adopt(found, text(body, "name", False) or "", this_machine(request))

    def relaunch_all(self, request: Request, body: dict) -> Done:
        """The Available sessions the client showed the person, brought back: what it confirmed."""
        sids = body.get("sids")
        if not (isinstance(sids, list) and all(isinstance(sid, str) for sid in sids)):
            raise Refused(400, "sids must be a list of session ids")
        self.remote_needs_sdk(request)
        return self.hub.relaunch_all(sids, this_machine(request))

    def answer_offer(self, request: Request, body: dict) -> Done:
        take = body.get("take")
        if take is not None and not isinstance(take, bool):
            raise Refused(400, "take must be true, false or null (Later)")
        return self.hub.answer_offer(take)   # nothing opens: the person starts the demo from New session

    def tour_seen(self, request: Request, body: dict) -> Done:
        """Features the tour has shown (store.see_features), and the version whose notes it
        showed (notes)."""
        ids, notes = body.get("ids"), text(body, "notes", False)
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise Refused(400, "ids must be a list of feature ids")
        self.store.see_features(ids)
        if notes:
            self.store.set_setting(NOTES_SEEN, notes)
        return Done()

    def tour_at(self, request: Request, body: dict) -> Done:
        """Where the tour under way resumes (tour.Tour.where), or null once it's over."""
        at = text(body, "at", False)
        if at is not None and not TOUR_PLACE.fullmatch(at):
            raise Refused(400, "at must be a tour's place, such as tour:answer, or null")
        if at is None:
            self.store.clear_setting(TOUR_AT)
        else:
            self.store.set_setting(TOUR_AT, at)
        return Done()

    def note_input(self, request: Request, body: dict) -> Done:
        """The app's last input (Hub.note_input), {"at": a UTC time}."""
        at = text(body, "at")
        if away.parse(at) is None:
            raise Refused(400, "at must be a time, such as 2026-10-28T12:00:00+00:00")
        self.hub.note_input(at)
        return Done()

    def shutdown_requested(self, request: Request, body: dict) -> Done:
        """Stop, once this answer has gone: a client found it running older code."""
        if self.stop is None:
            return Done(False).say("this daemon can't be stopped from here", "warning")
        if self.stopping:   # another client asked first: only that one stopped it
            return Done(False).say("the daemon is stopping already")
        self.stopping = True
        self.loop.call_soon_threadsafe(self.stop)
        return Done().say("the daemon is stopping")

    def new_session(self, request: Request, body: dict) -> Done:
        """A session in an existing directory, by its absolute path, run by a host or in a
        tab. In a tab only for a client on this machine (no_remote_tab). By a host only in SDK
        mode (features.py: EXPERIMENTAL, the author's alone until Anthropic's terms are
        confirmed)."""
        cwd = text(body, "cwd")
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise Refused(400, f"cwd must be an existing directory's absolute path: {cwd!r} isn't")
        how = text(body, "runner", False) or "sdk"
        if how not in ("sdk", "tab"):
            raise Refused(400, "runner must be sdk or tab")
        if how == "sdk" and not self.hub.sdk:
            raise Refused(403, "SDK mode is off: this wheelhouse doesn't host sessions")
        self.no_remote_tab(request, how)
        return self.hub.new_session(cwd, text(body, "name", False) or "", text(body, "ticket", False) or "",
                                    text(body, "brief", False) or "", how, text(body, "model", False),
                                    text(body, "effort", False))

    def session_command(self, request: Request, body: dict) -> Done:
        """Relaunch with the host a client was shown, (pid, start time), stops that host and
        starts it again, with `compact` true once the session is compacted (the offer
        compact_first says to make); without, it brings back one not running. Park and Forget
        ("end") say how (HOW): ask a running session, act now on one not running, cancel the
        request, or force it."""
        hub, sid, action = self.hub, request.path_params["sid"], request.path_params["action"]
        if action in ("park", "end"):
            how = body.get("how")
            if how not in HOW:
                raise Refused(400, f"how must be one of {', '.join(HOW)}")
            if how == "ask":
                return hub.ask(sid, action, body.get("compact") is True)
            return HOW[how](hub, sid, action)
        if action == "relaunch":
            host = body.get("host")
            if host is None:
                self.remote_needs_sdk(request)
                return hub.relaunch(sid, this_machine(request))
            if not (isinstance(host, list) and len(host) == 2 and all(isinstance(n, int) for n in host)):
                raise Refused(400, "host must be [pid, start time]")
            may_tab = this_machine(request)   # its host gone meanwhile, it may come back as a tab
            if body.get("compact"):
                return hub.compact_then_relaunch(sid, tuple(host), may_tab)
            return hub.stop_host(sid, tuple(host), may_tab)
        if action == "mode":
            want = text(body, "mode", False)
            if want is not None and want not in ("queued", "immediate"):
                raise Refused(400, "mode must be queued or immediate")
            if want is not None and want == mode(hub.row(sid)):
                return Done(False)   # last write wins: it's that already
            return hub.toggle_mode(sid)
        if action == "wake":   # Ctrl+S or Alt+S on one not running, confirmed: it comes back sending
            self.remote_needs_sdk(request)
            return hub.wake_and_send(sid, text(body, "ref", False), text(body, "text", False), this_machine(request))
        if action in ("send", "send-now"):
            return hub.submit((sid, text(body, "ref", False)), text(body, "text"), now=action == "send-now")
        if action == "rename":
            return hub.rename(sid, text(body, "name"))
        if action == "fork":
            refs, branch = body.get("refs", []), body.get("branch")
            if not (isinstance(refs, list) and all(isinstance(r, str) for r in refs)):
                raise Refused(400, "refs must be a list of item refs")
            if branch is not None and not isinstance(branch, str):
                raise Refused(400, "branch must be a branch name or null")
            self.remote_needs_sdk(request)
            return hub.fork(sid, refs, branch or None, this_machine(request))
        if action == "mcp":
            do = text(body, "do")
            if do not in MCP_DOS:
                raise Refused(400, f"do must be one of {', '.join(MCP_DOS)}")
            return hub.mcp(sid, do, text(body, "server", False) or "", text(body, "url", False))
        if action == "model":
            s = self.store.session(sid)
            return hub.set_model(sid, models.check_model(text(body, "model"), models.own(s) if s is not None else ()))
        if action == "effort":
            return hub.set_effort(sid, models.check_effort(text(body, "effort")))
        if action == "shell":   # the host hands the session to a tab
            self.no_remote_tab(request, "tab")
        if action == "compact":
            then = text(body, "then", False)
            if then is not None and then not in THEN:
                raise Refused(400, f"then must be one of {', '.join(THEN)}")
            return hub.host_command(sid, action, text(body, "notes", False), then)
        if action in ("interrupt", "shell"):
            return hub.host_command(sid, action)
        commands = {"unpark": hub.unpark, "dispatch": hub.send_queue}
        if action not in commands:
            raise Refused(404, f"no command {action}")
        return commands[action](sid)

    def open_shell(self, request: Request, body: dict) -> Done:
        """Shell (#257): a quick shell's tab, on this machine's screen, so refused (403) from
        another machine, where nobody would see it."""
        if not this_machine(request):
            raise Refused(403, "a shell opens on the wheelhouse's own machine: this wheelhouse doesn't open them remotely")
        return self.hub.open_shell(text(body, "sid", False))

    def permission(self, request: Request, body: dict) -> Done:
        """Allow, Always or Deny, once: a permission already decided, by another client or
        an outbox replayed late, is a conflict."""
        sid, ref = request.path_params["sid"], request.path_params["ref"]
        if self.item(sid, ref)["kind"] != "permission":
            raise Refused(400, f"{ref} isn't a permission")
        try:
            return self.hub.answer_permission(sid, ref, text(body, "decision"), text(body, "message", False) or "")
        except KeyError:
            raise Refused(409, f"{ref} has been decided already") from None

    @staticmethod
    def group_of(body: dict) -> str:
        group = body.get("group")
        if not isinstance(group, str):
            raise Refused(400, "group must be a string")
        return group

    def order_items(self, request: Request, body: dict) -> Done:
        """The person's order for a group of items: {group, keys: [[session, ref], ...]}, a
        key's own group third where each has its own."""
        keys = body.get("keys")
        if not (isinstance(keys, list) and all(isinstance(k, list) and len(k) in (2, 3)
                                                and all(isinstance(p, str) for p in k) for k in keys)):
            raise Refused(400, "keys must be a list of [session, ref] pairs, each with its group or none")
        return self.hub.reorder_items(self.group_of(body), [tuple(k) for k in keys])

    def order_sessions(self, request: Request, body: dict) -> Done:
        """The person's order for a group of sessions: {group, sids: [...]}."""
        sids = body.get("sids")
        if not (isinstance(sids, list) and all(isinstance(sid, str) for sid in sids)):
            raise Refused(400, "sids must be a list of session ids")
        return self.hub.reorder_sessions(self.group_of(body), sids)

    def close(self, request: Request, body: dict) -> Done:
        closed = body.get("closed", True)
        if not isinstance(closed, bool):
            raise Refused(400, "closed must be true or false")
        status = body.get("status")   # Ctrl+Z: the status it reopens as, the one it had
        if status is not None and not isinstance(status, str):
            raise Refused(400, "status must be a string")
        return self.hub.close(request.path_params["sid"], request.path_params["ref"], closed, status)

    def run_command(self, request: Request, body: dict) -> Done:
        """Run, on a command item (#257): a quick shell's tab running the text, so refused (403)
        from another machine, as Shell is."""
        if not this_machine(request):
            raise Refused(403, "a command runs on the wheelhouse's own machine: this wheelhouse doesn't run them remotely")
        send = body.get("send")
        if not isinstance(send, bool):
            raise Refused(400, "send must be true or false")
        now = body.get("now", False)   # Run, send now (#365): absent from an older app's request
        if not isinstance(now, bool):
            raise Refused(400, "now must be true or false")
        try:
            return self.hub.run_command(request.path_params["sid"], request.path_params["ref"], text(body, "text"),
                                        send, now)
        except ValueError as e:
            raise Refused(400, str(e)) from e

    def pin(self, request: Request, body: dict) -> Done:
        pinned = body.get("pinned")
        if not isinstance(pinned, bool):
            raise Refused(400, "pinned must be true or false")
        return self.hub.set_pinned(request.path_params["sid"], request.path_params["ref"], pinned)


# the errors a request is answered with, each as its status (refusal): a command's is kept
# with its key, as any other (the database locked) may not happen again
ANSWERED = (Refused, api.Refused, served.Failed, SessionGone, KeyError, ValueError)


def refusal(e: Exception) -> JSONResponse:
    """An error as its status: a session gone or anything else not there 404, a bad request
    400, and a Refused as it says. Anything else is the daemon's own failure, 500, said on
    stderr with its traceback."""
    headers, extra = None, {}
    if isinstance(e, Refused):
        status, error, headers, extra = e.status, e.error, e.headers, e.extra
    elif isinstance(e, api.Refused):   # a module's route refusing
        status, error = e.status, e.error
    elif isinstance(e, served.Failed):   # a module's route failing: its bug, not the daemon's
        status, error = 500, str(e)
        print(f"wheelhouse daemon: {error}", file=sys.stderr, flush=True)
        traceback.print_exception(e.__cause__ or e)
    elif isinstance(e, (SessionGone, KeyError)):
        status, error = 404, str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)
    elif isinstance(e, ValueError):
        status, error = 400, str(e)
    else:
        status, error = 500, f"the daemon failed: {type(e).__name__}: {e}"
        print(f"wheelhouse daemon: {error}", file=sys.stderr, flush=True)
        traceback.print_exception(e)
    # its type too, so a client says what the hub in process said (a session gone, an item)
    return JSONResponse({**extra, "error": error, "type": type(e).__name__}, status, headers)


class Server(uvicorn.Server):
    """uvicorn's, but a signal to stop ends the event streams first, each once it has sent
    what it has, so a client sees its stream end cleanly rather than cut off; and once it's
    listening, it says where (listening), as in the lock (announce)."""

    def __init__(self, daemon: Daemon, config: uvicorn.Config, listening=None):
        super().__init__(config)
        self.daemon, self.listening = daemon, listening

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets)
        if self.started and self.listening is not None:
            self.listening()

    def handle_exit(self, sig, frame) -> None:
        if self.daemon.loop is not None:
            with contextlib.suppress(RuntimeError):   # the loop has closed already
                self.daemon.loop.call_soon_threadsafe(self.daemon.feed.close)
        super().handle_exit(sig, frame)


def main(address: str = ADDRESS, port: int = features.PORT, names=(), start_pipe: int | None = None) -> None:
    """Serve until stopped (Ctrl+C, SIGTERM from systemd, or POST /shutdown): one per user,
    or AlreadyRunning. Its token is made, under the lock, the first time, and reused after.
    start_pipe is the write end of the pipe of the app that started it (connect.start),
    which reads as ended when this process exits: kept open till then, as that is the
    signal, but kept from every process this one starts (hosts, tabs), which would
    otherwise hold it open after this one had gone."""
    if start_pipe is not None:
        try:
            os.set_inheritable(start_pipe, False)
        except OSError as e:   # a number that isn't an open descriptor: said in a line, as cli does
            raise ValueError(f"--start-pipe {start_pipe}: {e.strerror}") from None
    address = checked_address(address)
    allowed = hosts(address, port, names)
    store = Store()
    url = f"http://{address if ipaddress.ip_address(address).version == 4 else f'[{address}]'}:{port}"
    lock = take_lock(store.path.parent)
    try:
        # once the lock is held: a second daemon of this user's is AlreadyRunning
        with listener(address, port) as sock:
            token, said = auth.ensure(store.path.parent)
            if said:
                print(f"wheelhouse daemon: {said}", flush=True)
            daemon = Daemon(store, allowed, token, coordinate=True)
            server = Server(daemon, uvicorn.Config(daemon.app, host=address, port=port, log_level="warning"),
                            listening=functools.partial(announce, lock, url))
            daemon.stop = functools.partial(server.handle_exit, signal.SIGTERM, None)
            print(f"wheelhouse daemon (pid {os.getpid()}) on {url}, state in {store.path.parent}", flush=True)
            # Claude Code's models, read on a thread of their own with a store of their own (#434)
            threading.Thread(target=models.refresh, args=(Store(store.path),),
                             kwargs={"log": lambda line: print(f"wheelhouse daemon: {line}", file=sys.stderr, flush=True)},
                             name="model-catalogue", daemon=True).start()
            server.run(sockets=[sock])
    finally:
        lock.close()
