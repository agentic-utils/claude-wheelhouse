"""The models and effort levels offered (models.py, .plan/model-effort.md)."""

import asyncio

import pytest

from claude_wheelhouse import models


def test_the_table_is_the_decided_one():
    """Q51 and Q54: four pinned ids, no [1m] variant, every level for every model, the
    defaults by tier."""
    assert [(m.id, m.name, m.effort) for m in models.MODELS] == [
        ("claude-opus-5-5", "Opus 5.5", "high"), ("claude-sonnet-5-5", "Sonnet 5.5", "high"),
        ("claude-haiku-5-5", "Haiku 5.5", "xhigh"), ("claude-fable-5-1", "Fable 5.1", "high")]
    assert models.EFFORTS == ("low", "medium", "high", "xhigh", "max")
    assert models.DEFAULT_MODEL == "claude-sonnet-5-5", "Q50: Sonnet/High"


@pytest.mark.parametrize("model, effort, expected, desc", [
    (None, None, ("claude-sonnet-5-5", "high"), "nothing given: Sonnet 5.5 at high (Q50)"),
    ("claude-haiku-5-5", None, ("claude-haiku-5-5", "xhigh"), "a model alone: its tier's effort (Q54)"),
    ("claude-opus-5-5", "low", ("claude-opus-5-5", "low"), "any level, for any model"),
    (None, "max", ("claude-sonnet-5-5", "max"), "an effort alone: on the default model"),
])
def test_chosen(model, effort, expected, desc):
    assert models.chosen(model, effort) == expected, desc


@pytest.mark.parametrize("model, effort, error, desc", [
    ("opus[1m]", None, "model must be one of claude-opus-5-5", "an alias isn't a pinned id"),
    ("claude-opus-5-5[1m]", None, "model must be one of", "nor is the [1m] spelling"),
    (None, "bogus", "effort must be one of low, medium, high, xhigh, max", "Claude Code would ignore it silently"),
])
def test_chosen_refuses_what_isnt_in_the_table(model, effort, error, desc):
    with pytest.raises(ValueError, match=error.replace("[", r"\[")):
        models.chosen(model, effort)


def test_the_catalogue_is_the_table():
    cat = models.catalogue()
    assert [m["id"] for m in cat["models"]] == [m.id for m in models.MODELS]
    assert cat["efforts"] == list(models.EFFORTS) and cat["default"] == models.DEFAULT_MODEL


@pytest.mark.parametrize("row, expected, desc", [
    ({"model": "claude-opus-5-5"}, "claude-opus-5-5", "a row with the column"),
    ({"name": "x"}, None, "one without it: a plain dict, or older code's view"),
])
def test_field(row, expected, desc):
    assert models.field(row, "model") == expected, desc


# Claude Code's live catalogue (#434)

from datetime import datetime, timedelta, timezone  # noqa: E402

from claude_wheelhouse.store import Store  # noqa: E402

from conftest import LIVE_MODELS  # noqa: E402


@pytest.fixture
def live(tmp_path):
    store = Store(tmp_path / "live.db")
    store.set_model_catalogue(LIVE_MODELS)
    return store


def test_the_aliases_models_are_offered(live):
    """Each alias's pinned id and name, deduped, default skipped; Sonnet's is the default (Q50)."""
    assert [(m.id, m.name, m.effort, m.efforts[-1]) for m in models.offered()] == [
        ("claude-opus-5-6", "Opus 5.6", "high", "max"), ("claude-fable-5-2", "Fable 5.2", "high", "max"),
        ("claude-sonnet-5-6", "Sonnet 5.6", "high", "max"), ("claude-haiku-5-5", "Haiku 5.5", "high", "high")]
    assert models.default_model() == "claude-sonnet-5-6"
    assert models.chosen(None, None) == ("claude-sonnet-5-6", "high")


@pytest.mark.parametrize("model, ok, desc", [
    ("claude-opus-5-6", True, "an alias's model"),
    ("claude-opus-5-5", True, "an older pinned id Claude Code still lists (Q49)"),
    ("claude-haiku-4-5-20251001", True, "a dated one"),
    ("claude-fable-5-1", True, "the built-in table's, even once a catalogue doesn't list it"),
    ("opus", False, "an alias isn't a pinned id"),
    ("default", False, "nor is default"),
])
def test_check_model_takes_any_id_in_the_catalogue(live, model, ok, desc):
    if ok:
        assert models.check_model(model) == model, desc
    else:
        with pytest.raises(ValueError, match="model must be one of claude-opus-5-6"):
            models.check_model(model)


@pytest.mark.parametrize("model, name, effort, efforts, desc", [
    ("claude-opus-5-5", "Opus 5.5", "high", models.EFFORTS, "a pinned id: its own entry's name"),
    ("claude-haiku-5-5", "Haiku 5.5", "high", ("low", "medium", "high"), "xhigh (Q54) clamped to what it offers"),
    ("claude-haiku-4-5-20251001", "Haiku 4.5", "xhigh", models.EFFORTS, "no levels given: every level"),
    ("claude-fable-5-1", "Fable 5.1", "high", models.EFFORTS, "off the catalogue: the built-in table's name"),
    ("claude-x-9", None, "high", models.EFFORTS, "unknown"),
])
def test_names_and_efforts(live, model, name, effort, efforts, desc):
    assert (models.name(model), models.default_effort(model), models.efforts(model)) == (name, effort, efforts), desc


@pytest.mark.parametrize("current, extra, desc", [
    (None, None, "no session's model"),
    ("claude-opus-5-6", None, "one offered: not twice"),
    ("claude-opus-5-5", ("claude-opus-5-5", "Opus 5.5"), "an older one is kept at the end"),
])
def test_offered_keeps_the_sessions_model(live, current, extra, desc):
    ids = [(m.id, m.name) for m in models.offered(current)]
    assert ids[4:] == ([extra] if extra else []), desc


@pytest.mark.parametrize("entries, desc", [
    ([], "an empty read"),
    ([{"value": "default", "resolvedModel": "claude-opus-5-5", "displayName": "Default"}], "default alone"),
])
def test_a_read_offering_nothing_is_refused_and_the_last_kept(live, entries, desc):
    with pytest.raises(ValueError):
        live.set_model_catalogue(entries)
    assert models.default_model() == "claude-sonnet-5-6", desc


def test_an_unreadable_row_is_the_built_in_table(live):
    live.set_setting(models.CATALOGUE, "{not json")
    assert [m.id for m in models.offered()] == [m.id for m in models.MODELS]


def test_get_models_serves_the_catalogue(live):
    cat = models.catalogue()
    assert [m["id"] for m in cat["models"]][:1] == ["claude-opus-5-6"] and cat["default"] == "claude-sonnet-5-6"
    assert cat["names"]["claude-opus-5-5"] == "Opus 5.5" and cat["fetched_at"]
    assert cat["models"][3]["efforts"] == ["low", "medium", "high"]


@pytest.mark.parametrize("age, stale, desc", [
    (None, True, "none stored"),
    (timedelta(hours=1), False, "an hour old"),
    (timedelta(hours=25), True, "over a day old"),
])
def test_stale(age, stale, desc):
    text = None if age is None else models.json.dumps(
        {"fetched_at": (datetime.now(timezone.utc) - age).isoformat(), "models": LIVE_MODELS})
    assert models.stale(text) == stale, desc


@pytest.mark.parametrize("stored, fetched, read, desc", [
    (False, LIVE_MODELS, True, "none stored: read"),
    (True, None, False, "fresh: not read again"),
    (False, RuntimeError("no claude"), False, "a failed read: logged, the built-in table kept"),
])
def test_refresh(tmp_path, monkeypatch, stored, fetched, read, desc):
    store, said = Store(tmp_path / "r.db"), []
    if stored:
        store.set_model_catalogue(LIVE_MODELS[:2])

    async def fetch():
        if isinstance(fetched, Exception):
            raise fetched
        return fetched

    monkeypatch.setattr(models, "fetch", fetch)
    assert models.refresh(store, log=said.append) == read, desc
    assert bool(said) == isinstance(fetched, Exception), desc
    assert models.default_model() == ("claude-sonnet-5-6" if read else
                                      "claude-opus-5-6" if stored else models.DEFAULT_MODEL), desc


@pytest.mark.parametrize("requested, served, expected, desc", [
    (None, "claude-opus-5-6-20261201", "claude-opus-5-6", "a dated id: its model, never the bare claude-opus-5"),
    (None, "claude-opus-5-6", "claude-opus-5-6", "an exact id"),
    (None, "claude-opus-5", "claude-opus-5", "the bare id itself"),
    (None, "claude-haiku-4-5-20251001", "claude-haiku-4-5-20251001", "a catalogue id that is dated itself"),
    (None, "claude-opus-5-6-preview", None, "any other suffix names no model"),
    (None, None, None, "nothing answered"),
    ("claude-opus-5-6[1m]", "claude-opus-5", "claude-opus-5-6", "the model asked for wins, pinned"),
])
def test_ran_as(tmp_path, requested, served, expected, desc):
    store = Store(tmp_path / "ran.db")
    store.set_model_catalogue(LIVE_MODELS + [{"value": "claude-opus-5", "resolvedModel": "claude-opus-5",
                                              "displayName": "Opus 5"}])
    assert models.ran_as(requested, served) == expected, desc


@pytest.mark.parametrize("model, keep, ok, desc", [
    ("claude-fable-5-1", (), True, "the built-in table's, off the catalogue"),
    ("claude-opus-9", ("claude-opus-9",), True, "a session's own, kept"),
    ("claude-opus-9", (), False, "anyone else's"),
])
def test_check_model_keeps(live, model, keep, ok, desc):
    if ok:
        assert models.check_model(model, keep) == model, desc
    else:
        with pytest.raises(ValueError):
            models.check_model(model, keep)


def test_fetch_times_out_and_lets_the_process_go(monkeypatch):
    import claude_agent_sdk
    gone = []

    class Hung:
        def __init__(self, options=None):
            pass

        async def connect(self):
            await asyncio.sleep(10)

        async def disconnect(self):
            gone.append(True)

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Hung)
    monkeypatch.setattr(models, "FETCH_TIMEOUT", 0.05)
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(models.fetch())
    assert gone == [True]


def test_names_learnt_from_a_daemon():
    models.learn({"claude-opus-5-6": "Opus 5.6"})
    try:
        assert models.name("claude-opus-5-6[1m]") == "Opus 5.6"
    finally:
        models._names.clear()
