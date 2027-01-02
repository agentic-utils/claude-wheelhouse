# AGENTS.md

How to work on claude-wheelhouse. The README describes what the app does; `.plan/` holds
the designs. Read the matching `.plan/` doc before changing a feature it covers.

## Layout

`claude_wheelhouse/`:

- `cli.py`: the `claude-wheelhouse` entry point and its subcommands (`tui`, the default;
  `tutorial`, `notes`, `run`, `host`, `mcp`, `monitor`, `protocol`, `daemon`, `token`,
  `open-items`, `compaction-start` (the tab plugin's PreCompact hook, #244), `modules`).
  The app takes `--local`, or `--connect HOST:PORT` with `--token-file`; it and `daemon`
  take `--port`, `--usage-mode`, `--keepalive-hours` and `--enable-sdk` (`features.py`);
  `daemon` adds `--address`, `--name` (repeatable) and `--stop`; `tutorial` takes `--yes`.
- `store.py`: the SQLite store, the only source of truth. Schema, added columns,
  triggers, `PROTOCOL_VERSION`. Every public write is its own committed transaction.
  Clearing the inbox keys on `items.pinned` (`store.pinned`), never on an item's kind:
  `family`, `standing` and the TUI's Delete and Ctrl+A all skip a pinned item (#110).
- `hub.py`: what the wheelhouse knows and does, whatever shows it. Owns liveness, the session states
  and their verbs (`VERBS`, `.plan/session-states.md`), and
  Relaunch. Never imports Textual: it tells surfaces what happened as events.
- `tui.py`: the Textual app. Reads and acts through `self.client` (`client.py`);
  `self.hub` is that same `LocalClient` with `--local`, and None when the app goes
  through a daemon (`client.remote`). Threading (#327): Textual's event loop is the UI
  thread, and widgets are touched only there. Work that isn't a widget touch goes to a
  worker (`run_worker(thread=True)`) and comes back by `call_from_thread`: a conversation's
  fetch (`WheelhouseApp.conversation`) and its blocks' render (`show_detail`, numbered by
  `detail_gen` so an overtaken result is dropped). A daemon command is acknowledged before it is
  sent (#385): the handler paints what the press does (a busy button, `press`, through
  `WheelhouseApp.pressing`; a row's change, `RemoteClient.expect`; the box cleared), then
  `WheelhouseApp.send_off` sends it on the command lane, a worker, one at a time in the order
  asked, what it changed fetched there too (`RemoteClient.deferred`, `fetch_now`), and lands it
  on the UI thread, undoing the acknowledgement and saying why if it failed. Each waits for the
  one before it however long the daemon takes, and Ctrl+Z and Ctrl+R, sent off the lane, wait
  behind it (`behind_deletes`). A Delete's calls go on the lane too (`delete_off_thread`), so
  however many queue on a daemon that hangs, they hold one thread of the pool. A lane job hands
  its landing to the UI thread without waiting for it (`post_soon`), so a close waiting for the
  calls under way never holds up the job behind. In process, or
  through a synchronous client, it runs at once. A setting kept goes the same way, off the UI
  thread in order (`RemoteClient.aside`), as do the tour's place and features seen
  (`RemoteClient.tour_change`, laid over each inbox fetched before they're made). A read the UI
  needs goes on the lane too (`WheelhouseApp.read_off`, #391); a dialog that needs one opens
  as `Reading` at once and is swapped for the dialog when it lands (`open_after_read`). The
  effort slider shows the level asked for until it lands (`WheelhouseApp.efforts`), and a doc
  save that lands after more typing keeps that typing (`doc_written`'s keep). Input stays synchronous: `settle` repaints
  the inbox as a key lands, so the keys behind it act on the same rows (#312). The tick waits for input: it skips its refresh within `tui.TICK_WAIT` of a key or click
  and refreshes once input is quiet (`owed_tick`, #401), or once `tui.TICK_HOLD` has passed since its last refresh. The tick skips
  `paint_items` while `RemoteClient.version` (the sessions and inbox applied) and the app's
  state are as last painted.
- `daemon.py`: the hub served over HTTP and SSE (`.plan/remote.md`), once per user on
  `127.0.0.1:7428` (or `features.port()`). The app goes through it by default; `--local`
  runs a hub in process.
- `client.py`: the app's way to the hub, `LocalClient` (in process) or `RemoteClient`
  (the daemon). Both answer the same calls with the same values.
- `connect.py`: finding, starting, restarting and stopping (`halt`) the local daemon,
  through `daemon.lock` in the state directory; `--connect` for another machine's.
- `auth.py`: the daemon's token, `daemon.token` (mode 0600) beside the database.
- `fingerprint.py`: a hash of the package's source, so an app on newer code restarts a
  daemon on older code. Bump its `API` when the daemon's routes change incompatibly.
- `host.py`: a session run through the Claude Agent SDK, one detached process per session.
  Experimental, and off unless `features.sdk_enabled()`: read `features.py` first.
- `features.py`: every setting, read by one helper, `given()`: the flag, else
  `WHEELHOUSE_<KEY>`, else `KEY=` in the install directory's `.env`
  (`features.INSTALL_DIR`, the checkout, never the cwd), else
  `~/.config/claude-wheelhouse/.env`, else the default. Keys are upper case only, flags
  lower case. The settings: SDK mode's switch, `sdk_enabled()` (`ENABLE_SDK`), the plan
  usage mode, `usage_mode()` (`USAGE_MODE`), the daemon's port, `port()` (`PORT`), and how
  long a quiet session is kept warm, `keepalive_hours()` (`KEEPALIVE_HOURS`; 8 by default,
  0 for off), and the app's animation rate, `animation_fps()` (`ANIMATION_FPS`; 10 by
  default, 0 for off; `WheelhouseApp.pace` rests it while unfocused with nothing busy; the title
  and eyes draw at most `tui.EYES_FPS`, the overlay `tui.DOCK_FPS`; both timers go through
  `frame_due`, which yields to input and late frames, `tui.REST` and `tui.LATE`; `repaint.py`
  replaces Textual's partial update so a few cells cost a few cells; the session list's eyes
  and dots are drawn by small windows over its cells, `tui.RowCells`, which copy what the list
  draws beneath them, so a frame never draws the list's rows, and which the pointer passes
  through, `repaint.get_widget_at`; a pointer move with a newer one queued behind it is dropped,
  `repaint.move_replaced`, #403), and the gap
  after which the app says what happened meanwhile, `away_hours()` (`AWAY_HOURS`; 2 by default, 0 for off), and how long a
  completed inbox item stays in sight, `autocleanse_minutes()` (`AUTOCLEANSE_MINUTES`; 5 by default, 0 for off; tests run with
  it off, conftest, and set `app.autocleanse`), and the nice level launched sessions run at,
  `nice_level()` (`NICE`; 10 by default, 0 for off; `lower_priority()` runs in each host's
  start, and in `launch.run` before it execs Claude Code; never in the daemon, which the app
  waits on; a tab
  gets it on run's line as `--nice`, as wt.exe starts it with a fresh environment; conftest's
  `reniced` fakes `os.nice`), the CPUs every wheelhouse process may use, `max_cores()`
  (`MAX_CORES`; unset by default, no cap; `cap_cores()` pins every thread to the
  highest-numbered N allowed CPUs in the app's and the daemon's start, each host's and
  `launch.run`'s, next to `lower_priority()`; a tab gets it as `--max-cores`; conftest's
  `pinned` fakes `os.sched_setaffinity`), and the least time between the coordinator's digests,
  `coordinator_every()` (`COORDINATOR_EVERY`; 5 minutes by default, 0 for off). The README's Settings table lists them.
- `launch.py`: Windows Terminal tabs (`wt.exe` through `cmd.exe`, in the user's own
  window, `window_name`), the `claude` command line, and the protocol text injected into
  a session. Every launch passes `clean_env()`, which drops a parent Claude Code
  session's `CLAUDE*` variables: a claude started with them writes no transcript.
- `steps.py`: session steps (`.plan/session-steps.md`): what a session is told at a lifecycle
  event (Before Compact, Before Forget, On resume, After Compact, PR merged, Session start),
  an announce and add-ons, each a switch resolved as `features.given` does, then the
  `settings` table (`step.<event>.<switch>`), then `DEFAULTS`; and the handoff files
  (`handoffs/<session id>.md` beside the database) that `write_handoff` writes. Compaction's
  steps are SDK only (`SDK_ONLY`). Never imports Textual.
- `mcp_server.py`: the per-session `wheelhouse` MCP server. Each tool's docstring is its
  description to Claude, so it is user-facing text. The coordinator's own tools (#413,
  `.plan/coordinator.md`) register with `coordinator_tool`: refused for any other session, and
  removed from its server at start (`COORDINATOR_TOOLS`). The coordinator is the session whose
  `sessions.role` is `store.COORDINATOR` (`store.is_coordinator`), always named `store.COORDINATOR_NAME`
  (`Store.create_session` forces it, `Store` open renames an older one, `Hub.rename` refuses), and
  started by the daemon whenever there is none in SDK mode (#420, `Hub.keep_coordinator`, from
  `Daemon.tick` when `coordinate`, which only the daemon's `main` sets): at most one, SDK-hosted, at
  the head of the session list (`ordering.session_key`'s band), never a PR's owner
  (`Store.post_pr`, `Hub.sync_prs`). What it sends goes through `hub.send_or_queue` with
  `messages.kind` `store.FROM_COORDINATOR`, labelled `from coordinator for <person>`
  (`monitor.sender`). Its inbox (#413 part 2): `flags` rows (`Store.flag`, which touches the item,
  `store.touch`, so the daemon's delta carries it) put another session's item there; `client.inbox`
  adds them for the coordinator (`Store.flagged`, the daemon's `flag_why` column), `item_cells`
  prefixes their titles, Detail shows `flag_why`, and `bar_session` acts on a flagged item's own
  session. `tidy` closes as Delete does (`hub.close_item`, `hub.delete_family`, `store.closable`)
  only with a question of its own the person answered (`Store.person_said`), which it then closes.
  Every session's `remove_items` (#440) shares tidy's clearing (`mcp_server.clear`) with its own rule
  (`mcp_server.remove_skip`): only the person's own pin protects (`items.person_pinned`, set by
  `Store.set_pinned`; a doc's default pin and the session's don't), a pinned one is unpinned first as Delete
  does, and `Store.record_removal` posts a done task marked `store.REMOVAL_TRACE` as the person's record.
  `send` goes at once by default (`now`); `send_queue`, `close_session` (#416) and `park_sessions` (#420)
  share the Send button's, Stop & Forget's and Park's code (`hub.send_queue`, `hub.force`, `Store.request`;
  the last two through `mcp_server.act_on` and `targets`), `close_session` and `park_sessions` only with
  the id of the person's own message asking for it, which `host.format_turn` shows the coordinator.
  `create_session` and `unpark_sessions` (#428) need it too; they launch through the hub's module
  functions `hub.new_session` and `hub.relaunch` (Hub's methods wrap them), always hosted (`mcp_server.opener`).
  So do its other session controls (#428): `relaunch_sessions`, `compact_session`, `interrupt_session`,
  `rename_session`, `set_send_mode`, `set_model`, `set_effort`, `fork_session` and `reconnect_mcp`, each
  through the module function its Hub method wraps (`hub.stop_host`, `host_command`, `rename`, `set_mode`,
  `choose`, `fork_plan`/`fork_copy`/`fork_finish`, `ask_mcp`), refusing what the button refuses
  (`mcp_server.one`, `told`). A Relaunch it stops a host for is recorded with origin `coordinator`
  (`Store.set_relaunch`), which the daemon's hub takes up (`Hub.adopt_relaunches`). `Hub.digest_coordinator` sends it the activity digest
  (`features.coordinator_every`, `COORDINATOR_EVERY`). It proxies other sessions' permission prompts (#423):
  `Hub.tell_permissions`, on the daemon's tick and `LocalClient.background`'s, tells it (code at
  `store.PERMISSIONS_VERSION` or newer) of each as it is raised (a burst as one notice,
  `PERMISSION_SETTLE`; one answered first never told) and of each told one answered elsewhere; it asks the
  person as a question of its own, and `answer_permission` answers as the inbox's buttons do
  (`Store.answer_permission`, `by` `store.COORDINATOR`), only with the id of the person's own message
  written after the prompt was raised.
- `monitor.py` and `plugin/`: the tab session's plugin monitor and `/wheelhouse` skill.
- `adopt.py`: adopting a session the wheelhouse didn't launch.
- `fork.py`: forking a session (`Hub.fork`): its transcript copied by the Agent SDK's
  `fork_session`, a new worktree when the parent's in a linked one, and what the fork and
  its parent are told.
- `liveness.py`: whether a session is alive, by its Claude process, never the heartbeat;
  and stopping one (`stop`: SIGTERM, guarded by pid, start time and boot id, then SIGKILL to
  its process group after `KILL_AFTER`). Tests never signal a real process: stub `os.kill`
  (conftest stubs `os.getpgid` and `os.killpg`).
- `subagents.py`: A items for subagents, from the files Claude Code writes.
- `watchdog.py`: the subagent watchdog (#328): when a running subagent counts as quiet, read
  from its own transcript (`Follower`), its `quiet` declarations included, and the notice its
  session gets. `AgentWatcher.watch` runs it on the hub's clock; the store flags the item once
  per spell (`Store.flag_quiet`, `items.quiet_at`). Never imports Textual.
- `prs.py`: PR items (kind `pr`, ref `PR<number>`), found in the same transcripts
  (`PrWatcher`, run after the subagents' in `Hub.sync_agents`), and a pull request URL's
  parsing; GitHub's state comes from the PRs module through `Context.set_pr_states`.
- `columns.py`: how a column's slots share its rows, one rule for any column (weights per
  slot, kept as `layout.weights`; a splitter, `splitter.SlotSplitter`, between neighbouring
  weighted slots; the old splitter shares deleted on start). `WheelhouseApp.lay_columns` applies
  it. Never imports Textual.
- `rows.py`: each item kind's colour (`KIND_COLOUR`), a list row's full text on hover
  (`RowTips`), and its cells' own colours kept under the mouse and the cursor (`KeepColours`,
  #217), shared with the modules through `api.py`. Never imports Textual.
- `transcript.py`: a session's conversation, read from its Claude Code transcript.
- `transcript_usage.py`: a session's token use, read from its transcripts (`parse`,
  `UsageFollower`, `follower`, `Snapshot`, `current`, `carry`), for the session list's
  context bars and cache warmth, and for the stats module through `api.py`'s re-exports.
- `plan_usage.py`: the account's session and weekly usage, from `/usage` asked of
  Claude Code every 5 minutes (a one-shot `claude -p` by default, or one kept running with
  `--usage-mode persistent`), and, in SDK mode only, from SDK sessions' rate_limit_events.
- `api.py`: the module protocol (entry point group `claude_wheelhouse.modules`), and all a
  module imports of the wheelhouse: what it may use is re-exported there. Bump
  `WHEELHOUSE_API` on any breaking change to it. `SLOTS` names the seven places a pane goes
  (`tui.slot`, `.plan/modules.md`): an empty one collapses (`WheelhouseApp.collapse`). A pane
  dragged by its title swaps slots with another (`tui.Slot`, `WheelhouseApp.swap`), kept as
  `layout.slots` and placed at start by `tui.arrange`.
- `served.py`: the modules' daemon side, their routes (`api.Route`, under `/m/<id>/`) and doc
  roots (`api.Module.doc_roots`, read through `/docs`), served by the daemon and, the same
  way, by `LocalClient` with `--local`; a pane reaches them with `Context.call` and
  `Context.show_doc`. `claude-wheelhouse modules disable <id>` (`api.DISABLED`) switches a
  module off from the next start. Module routes run off the hub's thread, waited on
  `daemon.MODULE_WAIT` then 504; `fingerprint.code` covers the installed modules too.
- `docroots.py`: the doc roots' allow-list (`confine`: a path resolved, symlinks and `..`,
  and kept to a `.md` file under a root; `write`, the doc editor's save (`POST /docs/write`), writes through it, or to a doc item's file, `permitted`), and where a repo's
  decisions are (`doc_dirs`: `docs/adr` under its git root, a linked worktree's main
  repository's (`main_root`), unless a session declared others with `set_doc_dirs`, Q114, which may be in another git
  repo beside it, #191; `decision_dirs` pairs each with the repo that looks there). A session in no git repo
  may still name one, absolute or relative to its directory (#220), listed under the repo the directory is in.
  Never imports Textual.
- `search.py`: the inbox's search (#273): which items a query matches, best first (`find`),
  for the popover (`tui.SearchItems`, opened by `WheelhouseApp.action_search`); a pick goes
  through `WheelhouseApp.go_to_item`. And the ids in Detail's text that name the session's
  items (#274, `linked`), made links to `LINK` that `tui.clickable_ids` turns into clicks
  going there too. Never imports Textual.
- `away.py`: the card of what happened while the person was away (#223,
  `.plan/since-you-were-away.md`): its groups read from the items (`card`), and the sessions
  that went quiet, which `Hub.note_quiet` notes as each refresh sees them (`observe`, the
  `away.quiet` setting, compared at a hub's start with the last hub's, `away.seen`). The app measures the gap (`features.away_hours`) and keeps its last
  input in `away.last_input`, both through the daemon's `/away` routes. Never imports Textual.
- `models.py`: the models and effort levels offered, from Claude Code's live catalogue (stored in settings, read by each SDK host and the daemon); its table is only the fallback.
- `helper.py`: the helper chat (#198, `.plan/helper-chat.md`): how-to questions answered by
  Haiku through the person's own login, one sandboxed `claude -p` over stream-json per chat,
  started at the first question (read-only tools, no MCP servers, settings, transcript or
  `WHEELHOUSE_*` variables). Never imports Textual.
- `facts.py` and `helper_facts.md`: the helper's fact sheet, a hand-written guide above
  the part `make facts` generates from the code, stamped for the source (below, The helper's
  fact sheet).
- `tutorial.py`: the tutorial's demo session: its directory, its brief (`BRIEF`, a line in
  capitals to the person first), New session's fields for it (`form`) and what the store
  records of it (`facts`).
- `tour.py`: the tour's progress, no Textual: which dialog shows and what moves each on
  (`CHECKS`), a new user's whole tour or an upgrader's top-up (`TOPUP`: the pending tips
  only, at Next, no demo), and what a start offers (`opening`: a paused tour, the invite, a
  top-up, or the badge alone for advanced features). The app paints it
  (`WheelhouseApp.show_tour`): the principles and the release notes as centred dialogs, the
  rest as callouts (`callout.py`). Where a tour is, kept as it goes in the `tour_at` setting,
  is what the title row's badge and `Alt+T` resume (`WheelhouseApp.action_tour`).
- `whatsnew.py`: the tour's dialogs (`DIALOGS`) and every feature a user can see
  (`FEATURES`), each registered against a dialog or as advanced: what a top-up offers
  (`pending`, by the store's `tour_seen` record, never by version) and the release notes
  (`notes`, `claude-wheelhouse notes`). `make stamp VERSION=...` gives `UNRELEASED`
  features their release (`.plan/tutorial-overhaul.md`).
- `callout.py`: the tour's callout, a box painted beside the pane a tour dialog describes,
  highlighting it and following it through a resize or a swap (`place`, a pure function;
  `PANES`, the one lookup from a tour pane id to its widget), the inbox scrolled to the rows
  its step needs as it starts (`bring`).
- `docblocks.py`: a doc rendered block by block, exactly as Rich renders it whole, with its
  map (`DocMap`: each block's source lines and rendered rows), for the viewer
  (`Transcript.line_at`, `Transcript.row_of`; `.plan/modules.md`, Q106), and its editor's
  (`tui.DocEditor`: opened by a click on a doc, in Detail and `DocView`; saved through the daemon, `POST /docs/write`, `docroots.write`, `WheelhouseApp.save_doc`).
  A doc item's thread and layout there, split or tabbed (`tui.DocPanes`, Ctrl+L):
  `.plan/docs-section.md`.
  Never imports Textual.
- `mdserve.py`: a doc opened in the browser (#436, Alt+Shift+B, `WheelhouseApp.action_open_in_browser`):
  a server on `127.0.0.1` started on first use (`DocServer`), behind a per-process token, serving
  only the docs published to it (read on the command lane, `browser_read`, `read_off`),
  rendered by markdown-it-py with raw HTML off and a nonce CSP (scripts: its own, and pinned
  mermaid by its hash), their stamp (polled by the page, which reloads; stat'd here, not read),
  and the pictures and docs under the doc's directory, resolved, none in a dot directory.
  `open_url`, by platform: macOS `open`, Windows `os.startfile`, elsewhere (WSL too) `open`, else
  `xdg-open`, else `webbrowser`; a failure says the URL. Stubbed in tests.
  Never imports Textual.
- `compactor.py`: what every compaction scene shares: the cycle's scene (`scene_for`, seeded
  by the cycle's id, never the session's previous one while there's another, unless
  `WHEELHOUSE_SCENE` names one, #340), the cast's
  excerpts drawn per cycle without repeats (`schedule`, seeded the same way) (#244), the
  conversation's plain line per stage (`stage_line`), and the `dock` entry (`dock_text`: stage,
  start, cycle id, scene, newest excerpt), which the app's `CompactorOverlay` shows over the
  middle of the conversation while a cycle runs and for `LINGER` seconds after it ends (#287,
  #324). Never imports Textual.
- `preview.py`: `claude-wheelhouse scene <name>` (`make scene NAME=<name>`, #340), one scene
  played in the terminal through the hub's `compaction_entries` and the app's own
  `CompactorOverlay`, a made-up cycle at a time, with no daemon or session.
- `scenes/`: the compactor's scenes (#304), one module each, in `SCENES` (`scenes/__init__.py`):
  `base.py` the `Scene` interface (excerpts, captions, small stills, the big animated frame) and
  the canvas, frame sizes (60 by 12 big, in every frame), tick rate and colour roles they
  share; `star_wars.py` the detention-level trash compactor (art B), `star_trek.py` the
  engine room (scene A), `red_dwarf.py` Holly's senility (scene B), `men_in_black.py` the neuralyzer (scene C), `hitchhikers.py` the whale and the petunias (scene D), `temple_of_doom.py` the spiked room (scene E), `wrong_trousers.py` the train chase (scene F), `doctor_who.py` Flatline's shrinking TARDIS (scene G), `goldfinger.py` the car crusher (scene H). A new scene records its own golden file, `tests/golden/<name>.json`. Never imports Textual.
- `splitter.py`, `knurl.py`, `emoji.py`, `unsent.py`: TUI pieces (dividers, scrollbars,
  emoji shortcodes, unsent text).
- `protocol.md`, `protocol_sdk.md`, `protocol_tab.md`, `protocol_decisions.md`: what a
  launched session is told; `protocol_coordinator.md` is appended for the coordinator
  (`launch.protocol_for`). `claude-wheelhouse protocol` prints it as a session gets it.

`modules/` holds the modules (`.plan/modules.md`), each its own distribution, a uv workspace
member and a dependency group of the same name (`pyproject.toml`): `modules/stats` is
`claude-wheelhouse-stats`, the stats pane (`pane.py`) and its drawing, charts and gauges
(`stats.py`), with its tests in `modules/stats/tests`; `modules/design` is
`claude-wheelhouse-design`, the Decisions pane (`pane.py`: the pane, its route
`GET /m/design/decisions` and its doc roots, the decision directories `api.decision_dirs` gives)
and the scan of those directories (`scan.py`, each file read again only when its stat
changes), with its tests in `modules/design/tests` and the pane's pilot tests, which need
core's fixtures, in `tests/test_decisions_pane.py`; `modules/prs` is `claude-wheelhouse-prs`,
the PRs pane, its route and its cache of GitHub's state (`prs.db`), with its tests in
`modules/prs/tests` and `tests/test_prs_pane.py`. Core never imports a module: the app
finds them by entry point, and must run with none installed (`test_api.py`). A module's
list that sets `TAB_LIST` is a Tab stop after the inbox (`tui.tab_stops`), and
`Context.open_doc` opens a doc full screen (`DocView(file=...)`). A pane's widget, or an
ancestor of the one under the pointer, with `menu_at(x, y)` returning an `api.Menu` gets a
right-click menu at that row (`tui.PaneMenu`, after the session list's `session_menu`), and
`Context.send`, `setting`/`set_setting`, `confirm` and `ask` give a module the answer send
path, settings keyed `<id>.<name>`, the Yes/No dialog and a text prompt with suggestions
(`tui.Ask`). The PRs module's actions (#138) use them, merging on the daemon through
`POST /m/prs/merge`.

`tests/` mirrors the modules (`test_<module>.py`); `conftest.py` holds the shared fixtures,
and `transcripts.py` the transcripts the core's and the stats module's tests write.

## Run

- `make install` (installs uv if it's missing, then `uv sync --reinstall-package claude-wheelhouse`
  and each module's package, with every module in `modules/` or those `WITH="..."` names,
  `--no-group` for the rest, and writes the modules left out to
  `.venv/.wheelhouse-installed`, as `without: stats`), then `make run` (`ARGS="..."` passes args;
  it runs `make install` first, with every module but the stamp's, when that stamp is missing or
  older than `pyproject.toml`, `uv.lock` or a module's `pyproject.toml`, so a module added since
  installs by default. A stamp from before held the modules installed, when stats was the only
  one: `stats` or empty leaves none out, `none` leaves out stats). Every target
  depends on the stamp and runs `uv run --no-sync`, so a module left out stays out; `uv run`
  alone syncs the default groups, every module included. The stats module's tests share
  core's `tests/transcripts.py` (pytest's `pythonpath = ["."]`) and skip without it installed. `make args` (`claude-wheelhouse args`, hidden from `--help`, `cli.args_text`)
  lists the app's flags with their settings' names (`features.SETTINGS`).
  `make stop` (`claude-wheelhouse daemon --stop`) stops the daemon. `make scene NAME=<name>`
  (`claude-wheelhouse scene`) plays a compaction scene in the terminal (`preview.py`). `make tutorial` (`claude-wheelhouse tutorial`), with the app and daemon stopped, has the
  next start offer the tutorial again. `make` lists the targets. Python 3.12, managed by uv.
- The install is editable: `.venv` imports this checkout. In another clone or worktree,
  that venv's `pytest` script imports the main checkout, not yours. Run
  `uv run python -m pytest` from your clone's root, or set `PYTHONPATH=<your clone>`.

## Test

- Run `uv run python -m pytest` (or `make test`, which runs the `pytest` script, in the main
  checkout only: see above). `pyproject.toml` adds `-n auto`; `-n 0` runs
  serially.
- Inside a wheelhouse session, first `unset WHEELHOUSE_DB WHEELHOUSE_SESSION_ID WHEELHOUSE_TOKEN`.
  `conftest.py` refuses to run (`test isolation: ...`) while the database or its state
  directory resolves under `~/.local/state/claude-wheelhouse`. Don't weaken that guard.
- The autouse `isolated_db` fixture gives every test its own database. Other autouse
  fixtures turn SDK mode off (`sdk_off`; a test of it takes `sdk_on`), run sessions as
  tabs, stub the plan usage poll (no test runs the real `claude`: `test_plan_usage.py`
  uses a fake, and `WHEELHOUSE_CLAUDE` points every other probe, a test-started daemon's
  too, at one that isn't there), the tutorial offer and the dwell timer. A test that needs a real host or the shipped behaviour opts in explicitly.
- No test starts Windows (#388): on WSL a real `cmd.exe` or `wt.exe` opens a Windows
  Terminal tab. `no_windows_started` refuses any process start whose program is `cmd.exe`,
  `wt.exe` or `powershell.exe`, and fails the test even when the code caught the error.
  A child process finds refusing fakes of them first on PATH (`windows_blocked`).
  Stub the launch (`launch.open_tab`, `launch.open_shell`), or take `fake_launchers`.
- A test marked `both` runs three ways (the `via` fixture): through a hub in process, and
  through a daemon served on the test's database, fetching at each refresh or on the
  client's own threads. Mark a TUI test `both` when its behaviour must hold through the
  daemon too.
- A test that depends on the app's timers (Sink moves, the dwell, `tick`, `animate`)
  uses the `clock` fixture and moves time with `clock.advance`. Never sleep on wall-clock
  time. The fixture fails on any app timer it doesn't know: add it to the fixture.
- Prefer parametrised tests: one case per line, ending in a description used in the
  assertion message.
- `make helper-eval` (`tests/helper_eval.py`, never collected) asks the helper chat how-to
  questions through real Haiku on your login, a few pence of plan usage, and checks its
  answers and its sandbox. Run it by hand before a release that touches keys or the helper,
  or after a Claude Code update; add a question when an answer goes wrong.
- `test_host` pins Agent SDK internals (`Host.control`): rerun it after bumping
  `claude-agent-sdk`.

## State

The state directory is the database's: `~/.local/state/claude-wheelhouse/`, or the
directory of `WHEELHOUSE_DB`. It holds `wheelhouse.db` (WAL), `daemon.token`,
`daemon.lock`, `daemon.log`, `launch.log`, `app.log` (the app's slow spots, `pane_timed`, and the loop's lag, `LoopLag`), the tutorial's scratch directory, and
`hosts/<id>.log`, each SDK host's output (SDK mode, experimental). A module
that keeps files of its own gets it as `api.Context.state_dir`. Environment variables:
`WHEELHOUSE_DB`, `WHEELHOUSE_PORT` and the other settings' variables (`features.given`),
`WHEELHOUSE_TOKEN` (`--connect`), `WHEELHOUSE_DECISIONS=0`,
`WHEELHOUSE_SESSION_ID` and `WHEELHOUSE_PYTHON`, which a launched session is given,
`WHEELHOUSE_RUNNER` (`tab` or `sdk`; it never turns SDK mode on by itself),
`WHEELHOUSE_SCENE` (the scene every compaction plays, read by the hub: `compactor.FORCE`), and
`TEXTUAL_COLOR_SYSTEM`, which overrides the truecolour the app assumes under Windows
Terminal (`WT_SESSION` set and `COLORTERM` not: `cli.truecolour`), and
`WHEELHOUSE_CLAUDE`, the `claude` the usage probe runs instead (the tests' missing one).
Read from the system: `SHELL` (each tab runs `claude` through `$SHELL -lic`) and
`WSL_DISTRO_NAME` (the distro a tab opens in).
`make stop` (`claude-wheelhouse daemon --stop`) stops the local daemon; quit the app first,
or it starts another.

## The live database

Never open, write, migrate or delete `~/.local/state/claude-wheelhouse/wheelhouse.db`,
or anything else under `~/.local/state/claude-wheelhouse/`. It is the person's running
wheelhouse. Point experiments at a scratch path with `WHEELHOUSE_DB`, and with it either
`WHEELHOUSE_PORT` (another free port) or `--local`: the scratch app otherwise tries to start
its own daemon on the person's port, which theirs holds. Launching a session from it still
opens a real Windows Terminal tab running Claude Code.

## Compatibility with running sessions

Sessions keep running the code they started with, against the same database.

- Bump `PROTOCOL_VERSION` in `store.py` when a session on older code would mishandle the
  store or miss new behaviour (a protocol text change it must follow, a new item kind,
  changed tool semantics). Add a line to the comment above it saying what the bump is
  for. The wheelhouse then shows older sessions as needing a relaunch.
- Add columns through `ADDED_COLUMNS`; never drop or rename one older code still reads.
- Triggers are versioned: their names carry `TRIGGERS_VERSION`. To change a trigger's
  body, bump `TRIGGERS_VERSION`; opening drops older versions and keeps newer ones. A
  trigger must stay harmless when older and newer versions fire together. To retire one,
  match it in a `RETIRED_*` pattern so every version is dropped on open.

## The helper's fact sheet

`claude_wheelhouse/helper_facts.md` is what the helper chat knows before it reads any source.
Its first line is a stamp: a version, a UTC time, and a hash of the source as git's index
holds it (the package's `.py` and `.md` files, the modules' `.py` files but their tests,
and the README; not the sheet, the tests, `.plan/` or this file). The pre-commit hook and
`test_facts.py` fail when the hash isn't the source's, so on every commit:

1. `git add` your change.
2. Check the sheet's guide (above its `generated` line) against it: a pane, a word, a file
   the guide names. Fix what it describes wrongly or leaves out. Never edit below that line.
3. `make facts`: the generated part (keys, buttons, palette, settings, features) written
   again from the code, and the sheet restamped and added. Run it even when the guide needed
   nothing: a commit that changes no source still gets a new version.
   It names any source you changed but didn't add, which the stamp leaves out.
4. Commit. The hook refuses a commit whose stamp isn't for its source, or that doesn't
   include the sheet.

`make hooks` installs the hook (`.githooks/pre-commit`, through `core.hooksPath`), once per
clone. It runs `python3 claude_wheelhouse/facts.py check --commit`, needing no venv. A
rebase's picks don't run it: after a rebase, `make facts` and commit, or CI's test catches it.

Two branches stamped apart conflict on the stamp line (and on the generated part, when both
change it), and their merge has a hash neither had. So batch merges are done locally, never
with GitHub's merge button: in a worktree of the batch branch, `git merge --no-ff --no-commit`
each PR's branch (so a merge with no conflict waits too), run `make facts`, with the sheet
conflicted or not (it drops both stamps for one a
version past them, regenerates its part and stages it; only a conflict in the guide needs a
person), commit the merge, and push. GitHub marks each PR merged once its head is in the
base. A PR's CI runs on its own tree until another lands first; from then on it conflicts
with the batch, and GitHub runs no PR checks on a conflicting PR. The pushed batch branch
runs the tests itself (`test.yml` runs on a push to `batch/**`), so that is the check that
counts once merging starts.

## Docs kept in step

Update these in the same commit as the behaviour they describe:

- `protocol*.md`, the MCP tool docstrings and `launch.JOINED_TEXT`: what sessions are told.
- `tutorial.py`'s `BRIEF` and `whatsnew.DIALOGS`' text: what the demo is told and what the tour says.
- `whatsnew.FEATURES`: every change a user can see adds a `Feature` in the same commit,
  with `version=UNRELEASED`. Set `where` to the tour dialog for the pane it changes, with a
  `tip` of at most two lines, or to `ADVANCED` when it is for experienced users only. A
  dialog shows at most `MAX_TIPS` (3) tips, counting SDK-only ones: past that, keep the tips
  that matter most to a new user and set the rest to `ADVANCED`, notes only (a test fails). Its
  box must also stay clear of what its step points at on an 80x24 screen (another test). A
  module's pane has a dialog of its own (`pane` its module's id, as `stats` and `decisions`),
  so its tips show only with that module loaded: core never advertises a module's pane. Give
  it a one-line `note` for the release notes. Fixes add nothing. Never change or reuse a
  released feature's id. Between releases `pyproject.toml`'s version is a `.dev` one (say
  `0.3.0.dev0` after 0.2.0): a release version fails the tests while any feature is
  `UNRELEASED`, until `make stamp` gives them that version.
- `tui.py`'s `DESCRIBE` (each binding's line in the `F1` overlay; a test fails when a binding
  has none), `BUTTONS` (each button's tooltip and overlay line), `SEND_RULES` and `MOUSE`.
- `README.md`: anything a user sees or does.
- The matching `.plan/` doc when a design decision changes.
- `helper_facts.md`'s guide, then `make facts`: every commit (The helper's fact sheet).

## Commits

- Subject: `#<issue>/<type> <description>`, for example
  `#16/fix a task posted with alternative or reverse is refused naming that field, not why`.
  The issue must be a real GitHub issue on agentic-utils/claude-wheelhouse; open one first
  if none fits. Types: feat, fix, docs, test, refactor, perf, chore, build, revert.
- The description is plain lower-case prose saying what now holds, not what was done.
- A subject starts with `#`, which git reads as a comment line wherever it opens the message
  in an editor (a rebase, a commit without `-m`), dropping it: pass `-c core.commentChar=';'`,
  as `git -c core.commentChar=';' commit` or `rebase`.
- Branches: `doug/<issue>-<slug>`.

## Writing

No em-dashes in prose, code comments or UI text: use commas, colons, parentheses or a
new sentence. User-facing text is British English.
