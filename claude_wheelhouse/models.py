"""The models and effort levels a session can run on (.plan/model-effort.md): what the New
session dialog, the Model action, the effort slider, the store's checks and the daemon's
GET /models all offer.

They come from Claude Code's own catalogue (get_server_info's models, #434), read by every SDK
host as it connects and by the daemon at start when the stored one is missing or a day old
(fetch), and kept in the settings table (CATALOGUE). The models offered are those the family
aliases (opus, sonnet, haiku, fable, ...) resolve to, each by its pinned full id, so a relaunch
never changes model by itself (Q49); any id in the catalogue is accepted, so a session pinned
to an older model keeps it. Before any catalogue is read, the built-in table (MODELS) stands in."""

import asyncio
import contextlib
import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class Model:
    id: str        # the pinned id passed to --model and set_model
    name: str      # as the person reads it
    effort: str    # its default effort
    efforts: tuple = ("low", "medium", "high", "xhigh", "max")   # the levels it offers


# the fallback, in force only until a catalogue has been read (#434)
MODELS = (Model("claude-opus-5-5", "Opus 5.5", "high"),
          Model("claude-sonnet-5-5", "Sonnet 5.5", "high"),
          Model("claude-haiku-5-5", "Haiku 5.5", "xhigh"),
          Model("claude-fable-5-1", "Fable 5.1", "high"))
BY_ID = {m.id: m for m in MODELS}
EFFORTS = ("low", "medium", "high", "xhigh", "max")   # every level any model offers
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_FAMILY = "sonnet"   # the default model is what sonnet resolves to (Q50)
TIER_EFFORT = {"haiku": "xhigh"}   # a family's default effort, else high (Q54)

CATALOGUE = "model_catalogue"   # settings: {"fetched_at": UTC ISO, "models": get_server_info's}
STALE = timedelta(hours=24)     # the daemon reads it again at start once it is this old
FETCH_TIMEOUT = 60.0            # seconds the daemon's read may take, connect included


@dataclass(frozen=True)
class Catalogue:
    offered: tuple            # the Models offered, in Claude Code's order
    known: dict               # id: Model, every id accepted (the fallback's too, for names only)
    accepted: frozenset       # the ids check_model takes
    default: str
    fetched_at: str | None = None


FALLBACK = Catalogue(MODELS, dict(BY_ID), frozenset(BY_ID), DEFAULT_MODEL)

_source = None   # a callable giving the stored catalogue's text, or None (Store registers itself)
_parsed: tuple[str | None, Catalogue] = (None, FALLBACK)


def read_from(source) -> None:
    """Where the stored catalogue is read from: the Store made last in this process."""
    global _source
    _source = source


def family(value: str, model_id: str) -> str:
    """The family an entry belongs to: its alias, or the word after claude- in its id."""
    if not value.startswith("claude-") and value != "default":
        return value
    parts = model_id.split("-")
    return parts[1] if len(parts) > 1 and parts[0] == "claude" else ""


def clamp(effort: str, efforts: tuple) -> str:
    """effort, or the highest level below it the model offers, else its lowest."""
    if effort in efforts:
        return effort
    below = [e for e in EFFORTS[:EFFORTS.index(effort)] if e in efforts] if effort in EFFORTS else []
    return below[-1] if below else efforts[0]


def parse(entries: list, fetched_at: str | None = None) -> Catalogue:
    """get_server_info's models as a Catalogue: the aliases' models offered (deduped by the id
    they resolve to, default skipped), every resolved id accepted. ValueError if it offers none."""
    known, offered = {}, {}
    for entry in entries:
        value, model_id = entry.get("value") or "", entry.get("resolvedModel") or entry.get("value")
        if not model_id or model_id == "default":
            continue
        efforts = tuple(e for e in entry.get("supportedEffortLevels") or EFFORTS if e) or EFFORTS
        tier = family(value, model_id)
        name = entry.get("displayName") or model_id
        if value == "default":   # "Default (recommended)": its own entry, if any, names it
            name = (entry.get("description") or "").split("·")[0].strip() or model_id
        model = Model(model_id, name, clamp(TIER_EFFORT.get(tier, "high"), efforts), efforts)
        if value != "default" or model_id not in known:
            known[model_id] = model
        if value != "default" and not value.startswith("claude-"):
            offered.setdefault(model_id, (tier, model))
    if not offered:
        raise ValueError("the catalogue offers no models")
    default = next((m.id for tier, m in offered.values() if tier == DEFAULT_FAMILY), next(iter(offered)))
    return Catalogue(tuple(known[i] for i in offered), {**BY_ID, **known}, frozenset(known), default, fetched_at)


def current() -> Catalogue:
    """The stored catalogue, parsed once per change; the fallback if none is stored or it
    can't be read."""
    global _parsed
    try:
        text = _source() if _source else None
    except Exception:
        text = None
    if text != _parsed[0]:
        try:
            stored = json.loads(text) if text else None
            _parsed = (text, parse(stored["models"], stored.get("fetched_at")) if stored else FALLBACK)
        except (ValueError, KeyError, TypeError, AttributeError):
            _parsed = (text, FALLBACK)
    return _parsed[1]


def stored(entries: list) -> str:
    """A catalogue as the settings row keeps it, fetched now (UTC). ValueError if it offers
    no models, so a bad read never replaces a good one."""
    parse(entries)
    return json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "models": entries})


def stale(text: str | None, now: datetime | None = None) -> bool:
    """Whether a stored catalogue wants reading again: none, unreadable, or STALE old."""
    try:
        at = datetime.fromisoformat(json.loads(text)["fetched_at"])
    except (TypeError, ValueError, KeyError):
        return True
    return (now or datetime.now(timezone.utc)) - at > STALE


async def fetch() -> list:
    """Claude Code's catalogue, from a throwaway client on the user's own claude (not the
    SDK's bundled copy, which lags)."""
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
    client = ClaudeSDKClient(options=ClaudeAgentOptions(cli_path=shutil.which("claude")))

    async def read() -> list:
        await client.connect()
        return ((await client.get_server_info()) or {}).get("models") or []
    try:
        return await asyncio.wait_for(read(), FETCH_TIMEOUT)
    finally:   # connected or not, timed out or not: the process goes
        with contextlib.suppress(Exception):
            await client.disconnect()


def refresh(store, log=print) -> bool:
    """The daemon's read at start (on its own thread): Claude Code's catalogue stored, if the
    one stored is missing or STALE. A failure is logged and leaves the last one in force."""
    if not stale(store.setting(CATALOGUE)):
        return False
    try:
        store.set_setting(CATALOGUE, stored(asyncio.run(fetch())))
        return True
    except Exception as e:
        log(f"model catalogue not read: {e}")
        return False


def offered(model: str | None = None) -> tuple:
    """The models offered, with model (a session's current one) kept at the end if it isn't."""
    cat = current()
    extra = () if model is None or any(m.id == model for m in cat.offered) else \
        (cat.known.get(model) or Model(model, model, "high"),)
    return cat.offered + extra


def default_model() -> str:
    return current().default


def check_model(model: str, keep=()) -> str:
    """model if Claude Code's catalogue or the built-in table has it, or it is in keep (a
    session's own: fork, or choosing it again, after the catalogue dropped it)."""
    cat = current()
    if model not in cat.accepted and model not in BY_ID and model not in keep:
        raise ValueError(f"model must be one of {', '.join(m.id for m in cat.offered)}"
                         f"{' (or another pinned id Claude Code lists)' if len(cat.accepted) > len(cat.offered) else ''}, "
                         f"not {model!r}")
    return model


def check_effort(effort: str) -> str:
    if effort not in EFFORTS:
        raise ValueError(f"effort must be one of {', '.join(EFFORTS)}, not {effort!r}")
    return effort


def efforts(model: str | None) -> tuple:
    """The levels a model offers: its catalogue entry's, else every level."""
    found = current().known.get(model or "")
    return found.efforts if found else EFFORTS


def default_effort(model: str) -> str:
    found = current().known.get(model)
    return found.effort if found else "high"


_names: dict = {}   # names a daemon's GET /models gave this process, which has no store (learn)


def learn(names: dict) -> None:
    """The names a daemon's catalogue gives (a remote TUI's, client.model_choices), for name."""
    _names.update(names)


def name(model: str | None) -> str | None:
    """A model's display name: the catalogue's (or the fallback's, or one learnt from the
    daemon), else None (an id from elsewhere). A transcript's requested model may carry a suffix
    (claude-opus-5-5[1m]): it is the same model."""
    base = (model or "").split("[")[0]
    found = current().known.get(base)
    return found.name if found else _names.get(base)


def by_name(text: str) -> str | None:
    """The id of the model a display name names (Opus 5.6), else None."""
    return next((m.id for m in current().known.values() if m.name == text), None)


def pinned(model: str) -> str:
    """A model id as a launch passes it: a known model's suffixed id (claude-opus-5-5[1m], as a
    transcript records a /model opus[1m]) as its pinned id, which is the same model with the
    same 1M window; any other id as it is."""
    base = model.split("[")[0]
    return base if base in current().known else model


def known(model: str) -> bool:
    return model in current().known


DATED = re.compile(r"-\d{8}$")   # a response id's date suffix


def ran_as(requested: str | None, served: str | None) -> str | None:
    """What a transcript says a session ran on, as a launch would pass it: the model it asked
    for (pinned), else the known id for the one that answered (a dated response id,
    claude-opus-5-5-20261001, is that model), else None: an answering id unknown names no
    model to launch."""
    if requested:
        return pinned(requested)
    known = current().known   # an exact id (claude-haiku-4-5-20251001 is one), else the id less its date:
    return next((i for i in (served, DATED.sub("", served or "")) if i and i in known), None)   # never claude-opus-5


def chosen(model: str | None, effort: str | None) -> tuple[str, str]:
    """A new session's model and effort: as given, else the default model and that model's
    default effort. Either given is checked against the catalogue."""
    model = check_model(model) if model is not None else default_model()
    return model, check_effort(effort) if effort is not None else default_effort(model)


def catalogue() -> dict:
    """The choices, for a client building the same ones (GET /models): the models offered,
    every known id's name (a session's older model, kept in the Model action), the default,
    and when Claude Code's catalogue was read (None: the built-in table)."""
    cat = current()
    return {"models": [{"id": m.id, "name": m.name, "effort": m.effort, "efforts": list(m.efforts)}
                       for m in cat.offered],
            "names": {i: m.name for i, m in cat.known.items()},
            "efforts": list(EFFORTS), "default": cat.default, "fetched_at": cat.fetched_at}


def own(session) -> tuple:
    """A session's own models, which check_model keeps taking for it (keep) after Claude Code's
    catalogue drops them: what it is set to and what its host last applied."""
    return tuple(m for m in (field(session, "model"), field(session, "applied_model")) if m)


def field(session, key: str):
    """A column a row may not have: one from older code's view, or a plain dict standing
    in for a row (launch.injected)."""
    return session[key] if key in session.keys() else None
