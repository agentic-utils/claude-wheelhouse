# Coordinator session: v0 design

A coordinator is a wheelhouse session whose only job is to help Doug steer the others. It reads every session's items and conversations, keeps an inbox of the items that matter for Doug's current focus, and relays his instructions to the sessions that own the work. It never does repo work itself.

v0 is for playing with for a few days. Anything that proves unneeded gets dropped, not polished.

## What Doug sees

- **Session list.** The coordinator is always the top row, in bold, above the ordering rules (parked included). There is at most one.
- **Making one.** In SDK mode the daemon starts one by itself whenever there is no coordinator row (#420): at its start and on each tick, so Stop & Forget brings a fresh one. It is SDK-hosted, starts in the home directory, not a repo, at the default model and effort with no brief, and is always named "Coordinator" (a rename is refused). One that exists but is parked or dead is left to Unpark, Restore and Relaunch. A start that fails is logged and tried again only after 5 minutes. New session has no Coordinator box.
- **Its inbox.** Selecting the coordinator filters the inbox to its own items plus the items it has flagged from other sessions. A flagged row is the real item, prefixed with its session's name, and shows the coordinator's one-line reason in Detail. Answering it, deleting it or opening it acts on the owning session's item, exactly as if Doug had clicked into that session. Send and the send bar act on that session too. A flagged item leaves the inbox once it is closed, dismissed or deleted.
- **Focus.** Doug tells the coordinator his focus in chat ("today it's the Magento staging work and anything blocking a merge"). The coordinator flags and unflags to match. There is no focus UI in v0.
- **Clicking through.** Every other session still works as today.

## What the coordinator can do

These MCP tools are new, and only a coordinator session gets them:

| Tool | Does |
|---|---|
| `list_sessions()` | Every session: name, cwd, synopsis, state (running, idle, parked, dead), open question and task counts |
| `list_all_items(since)` | Open items across every session, with session name, ref, kind, status and title; `since` limits it to changes after a time |
| `read_item(session, ref)` | One item's body and thread |
| `read_conversation(session, turns)` | The last N turns of a session's conversation, as text |
| `flag(session, ref, why)` / `unflag(session, ref)` | Put an item in, or take it out of, the coordinator's inbox |
| `send(session, text, ref, now)` | Send a message to a session, on an item ref or in general (`hub.send_or_queue`). By default it goes at once, whatever the session's send mode (#416); `now=false` queues it by the mode, as Doug's own sends go |
| `send_queue(session)` | Send a session's whole queue, as Doug's Send button does (`hub.send_queue`) |
| `close_session(sessions, asked)` | Close sessions Doug asked it to close, as his Stop & Forget does: a running one is asked, so it runs its own session-end steps; one not running is forgotten at once (`hub.force`). `asked` is the id of Doug's own message asking for it, which the coordinator's turns show as `(message N)` |
| `park_sessions(sessions, asked, compact)` | Park sessions Doug asked it to park, as his Park does, under the same rules as `close_session` (#420): a running one is asked, so it runs its own park steps (compacting after only if `compact`, never in a tab); one not running is parked at once; one parked already is left |
| `unpark_sessions(sessions, asked)` | Unpark sessions Doug asked it to unpark, as his Unpark does (#428): one parked and not running comes back where it left off, always hosted (`hub.relaunch`); one parked but still running is only marked unparked; one not parked is left. A `send` to a parked session waits, so the coordinator unparks first |
| `create_session(name, directory, brief, asked, model, effort)` | Start a new session Doug asked for, as his New session dialog does (#428, `hub.new_session`): hosted, with the brief as its first prompt. The brief is Doug's request in his own words, quoted, plus only the context the session needs (mediator, not manager); the tool returns it verbatim for the coordinator to show him. Refused for a missing name or one another session has (any case, checked in the insert's transaction), a directory that isn't an absolute path to one that exists (`~` expanded), the coordinator's own name, an empty brief, or a model or effort `models.py` doesn't know. `asked` as for `close_session`; there's no target item, so no newer-than rule |
| `relaunch_sessions(sessions, asked)` | Relaunch sessions Doug asked it to relaunch, as his Relaunch does (#428): one not running comes back where it left off, always hosted (`hub.relaunch`); a running host is stopped (`hub.stop_host`) and recorded in the store with origin `coordinator`, which the daemon's hub takes up and finishes (`Hub.adopt_relaunches`, as its own would be); a parked one is unparked. Refused mid-turn (the turn would be lost: Doug decides, as his confirm asks); past `COMPACT_FIRST_TOKENS` it needs `compact_first`, Doug's choice in his words, as Relaunch's dialog asks (true goes through `hub.compact_then_relaunch`, adopted by the daemon's hub as a compacting relaunch); while starting or relaunching already, busy, or in a terminal tab |
| `compact_session(session, asked, keep)` | Compact, as his Compact button does (`hub.host_command`): only a hosted session running on current code; `keep` is Doug's words on what to keep, else the session is asked |
| `interrupt_session(session, asked)` | Interrupt, as his Interrupt button does (`hub.host_command`): the turn stops, or a park, forget or relaunch under way is called off. Only where the button is on: hosted and running, or a host's session in an operation |
| `rename_session(session, name, asked)` | Rename (`hub.rename`), on an active session only, as the button: the name unique in any case, checked in the write's transaction (`Store.rename`'s `unique`), never the coordinator's |
| `set_send_mode(session, mode, asked)` | Mode, immediate or queued (`hub.set_mode`, the body of `Hub.toggle_mode`). Refused for a running session on code that can't queue, as Mode's "Can't queue: relaunch" |
| `set_model(session, model, asked)` / `set_effort(session, effort, asked)` | The model and effort pickers (`hub.choose`), checked against `models.py`; only on a session running in the wheelhouse and not out in a shell tab, as Model's button; refused for a tab's session or out of SDK mode |
| `fork_session(session, asked, name)` | Fork (`hub.fork_plan`, `fork_copy`, `fork_finish`, run in turn in the MCP server): hosted, in the same directory, no items moved, named as Doug said, else "<name> (fork)" as Fork names it, numbered "(fork 2)" and on when taken (unique either way). Refused for a tab's session, whose fork would be a tab |
| `reconnect_mcp(session, server, asked)` | Reconnect in the MCP servers dialog (`hub.ask_mcp`), nothing else from it: a server the session lists, while its host runs |
| `answer_permission(session, ref, decision, asked, message)` | Answer another session's permission prompt as Doug's Allow, Always allow or Deny does (#423), once he has said which. `asked` is the id of his own message, as for `close_session`, so the coordinator can never allow anything on its own. `always` only when Claude Code offered a rule; refused unless the item is that session's open permission |

The coordinator has no tool that runs a suggested command, adopts a session, opens a shell or hands a session over: those stay Doug's.

A coordinator's `send` arrives as `[wheelhouse] from coordinator for doug on REF:`, so the receiving session can tell it from Doug typing. The coordinator's protocol says it sends only what Doug asked it to send.

## Tidying other sessions' inboxes

Keeping the inbox lean is one of the coordinator's main jobs. Sessions post many items Doug doesn't need, and tuning every session's prompt is not worth it.

- The coordinator watches every live session's items and judges which matter to Doug's focus.
- From time to time, and whenever Doug asks, it posts a tidy-up question in its own inbox. The question summarises what it would clear, grouped by sort, for example "41 decisions you haven't opened, mostly #385 perf choices; 12 docs you've read; 6 tasks marked done". Each group is a bullet, and Doug can approve some groups and keep others.
- Once Doug answers, the coordinator calls `tidy(items, approval)`, `items` mapping each session to the refs Doug approved. A no means no tidy. `tidy` does exactly what Doug's Delete key does on each item: settled items are dismissed, questions and decisions are closed, and pinned items are skipped. `approval` must be the ref of the coordinator's own question, answered by a message of Doug's own, or `tidy` refuses. `tidy` then closes that question, so each approval is used once. So no clean-up happens without Doug saying yes.
- It never tidies an open question that is still waiting for Doug's answer, even when the approval covers it, nor an item with one among its children, nor a task or subagent Delete would refuse because it hasn't settled. It names such questions in the summary instead.

## Waking it up

The coordinator would cost a fortune if every item write in every session gave it a turn. Instead the daemon sends it a digest turn: `[wheelhouse] Activity since 11:20Z:` followed by one line per new or changed item in other sessions. A digest goes at most every 5 minutes, and only when something changed. `WHEELHOUSE_COORDINATOR_EVERY` (or `COORDINATOR_EVERY=` in `.env`) overrides the 5 minutes, and 0 turns digests off. A digest leaves out items closed, dismissed or deleted, so a tidy or a Delete costs no digest. It lists at most 40 items, then says how many more. None goes while the coordinator is parked, dead or mid-operation (a compaction included): what changed waits for the next. The window starts when the daemon first sees the coordinator, so a restart tells nothing from before it. Doug's own messages to it wake it at once, as for any session.

## Proxying permission prompts

Doug answers other sessions' permission prompts in the coordinator's inbox as questions, not as dialogs that pop up over his work (#423).

- **Told at once.** The daemon tells the coordinator of each prompt any other session raises, without waiting for the digest: `[wheelhouse] Permission prompts waiting on the person`, one line per prompt with its session, ref and tool call, and whether Claude Code offered a rule. A burst goes as one notice, once no new prompt has come for 2 seconds (at most 10 seconds after the first). A prompt answered before it is told is never told. The digest leaves permissions out.
- **Asked as a question.** The coordinator posts each as a question of its own: the session, the tool and the full call, standing on its own, with the options allow, always (only when offered) and deny.
- **Answered by Doug.** When he answers that question, or says so in chat ("approve Norgro's merge"), the coordinator calls `answer_permission` with his message's id, which must be written after the prompt was raised, so an earlier "go" never answers a newer prompt. It writes the same answer the inbox's buttons do (`Store.answer_permission`), marked as the coordinator's, so the session's host picks it up as usual.
- **Answered elsewhere.** When Doug answers one in its own session or dialog, or Claude Code withdraws it, the coordinator is told (`Answered elsewhere or withdrawn`) and closes its question. Never for one it answered itself.
- **Not told.** The coordinator's own prompts, which Doug answers as any session's. Nothing goes while it is parked, dead, mid-operation or on code older than `PERMISSIONS_VERSION` (no tool): the changes wait. A daemon restart tells every prompt still open again, and the coordinator skips any it already asked about.

## Never owning PRs

- The PR watcher skips the coordinator's transcript, and `post_item(kind="pr")` refuses for a coordinator.
- Its protocol (`protocol_coordinator.md`, added on top of the SDK protocol) says: no repo changes, no builders or worktrees. To get work done, it sends a message to the session that owns the work, or asks Doug to start a new one.

## Build

GitHub issue first, then two stacked PRs:

1. **The coordinator itself.** A `role` column on sessions, the tick box (replaced by the daemon's own start in #420), top-row bold sort, the read and send tools, PR exclusion, and the protocol text with a protocol version bump.
2. **Its inbox, tidying and digests.** A `flags` table (coordinator sid, session, ref, why, created), the inbox filter and row prefix, Detail's reason line, the `tidy` tool with its approval check, and the digest timer in the daemon.

## Left out of v0

- A focus field or focus UI.
- Several coordinators, or one per project.
- The coordinator starting, parking or ending sessions itself.
- The coordinator answering a permission prompt without Doug's word.
- Rolling up decisions (D items). They are only flagged if the coordinator thinks Doug should see one.
