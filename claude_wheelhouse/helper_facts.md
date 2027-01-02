<!-- fact sheet stamp: version 351, 2027-01-02T15:22:08Z, source 1daed3d9dcdc487b (make facts restamps it: AGENTS.md) -->
# Wheelhouse fact sheet

What the helper chat knows before any question. The guide below is written by hand; the
rest is generated from the code. Where this sheet, the README or the code disagree, the code
wins.

## What the wheelhouse is

A terminal app (Textual) that sits beside the person's Claude Code sessions. Each session
posts tasks, questions and decisions to it through the `wheelhouse` MCP server; the person
answers in the inbox, and the answers go back to the session. Sessions run as Windows
Terminal tabs (WSL), each a real Claude Code. The app talks to a daemon, one per user on
127.0.0.1:7428, which keeps the SQLite store; quitting the app leaves the sessions and the
daemon running.

## The screen

- Left column: the session list (each session's state, context bar and cache warmth), and
  under it the buttons that act on the highlighted session.
- Middle: the inbox (the item list: tasks, questions, decisions, subagents, PRs, docs), the
  conversation pane and the answer box with its send bar (Mode, Send).
- Right and the other slots: the modules' panes (stats, PRs, Decisions) when installed. With a
  session selected, the PRs pane shows its PRs alone and the Decisions pane its repo's decisions
  alone (with none, a line saying so: docs/adr or set_doc_dirs); with none selected, every repo's. A
  pane dragged by its title swaps places with another; Reset layout puts them back.
- Session info: with a session selected, the ⓘ at the stats pane's top right opens its id
  (C copies it), user, machine, directory, branch, model, mode, start, transcript, and its
  MCP server's pid and code, flagged when it is stale (relaunch the session after a pull).
  A stale session shows ⟳ in the session list too, and Relaunch all (Alt+Shift+L) restarts it
  along with the Available ones, so after a pull and a restart it lands every session on the new code.
- Inbox search: the 🔍 at the inbox's top right, or any plain character typed in the inbox,
  opens a search on ids and titles (the selected session's items, or every session's);
  Show hidden takes in items off the inbox. Enter or a click goes to the item.
- The footer lists the main keys; F1 lists every key and button.

## Words the app uses

- Item: anything a session posts. Kinds: task, question, decision, subagent (A), PR, doc, command (C: a shell command a session asks the person to run, with a Run button that opens it in an editable box with a "Send the output back" checkbox, then runs it in a quick shell's tab; Run there (Ctrl+Enter) has the output queued or sent by the session's mode, as a typed answer is, and while the checkbox is ticked a third button, Run, send now (Alt+S), sends it at once whatever the mode). A command is open (yellow, at the top, like an open question) until run, then running (shown as running work, Run shown but disabled) until the run ends; the tab then records how it ended, even when the command stopped the daemon: run (Run gone) on exit 0, else failed (red) with the exit code and, if the output was captured, its last 20 lines, Run enabled again. A tab closed before the command ends, or none taking the run up within 90 seconds, makes it failed too, with a note saying so.
- Daemon updated: an app whose daemon was replaced under it by other code (a make stop and make install) says "the daemon was updated: quit and restart the app" in its title, instead of "daemon unreachable: reconnecting".
- Queued and Immediate: a session's send mode. Queued holds answers until Send (Ctrl+S).
- Park: a session writes its handoff and stops, kept dimmed until Unpark.
- Busy (blue eye): from Park, Stop & Forget, Relaunch, Handover, New session, Adopt, a
  fork's new session or a compaction until it ends, sends and other
  operations are refused ("is busy parking: ... or Interrupt to abort it"); queueing stays open,
  Interrupt aborts it, and a park or Stop & Forget not done in 15 minutes fails with a warning.
- Forget: the session leaves the wheelhouse (its data deleted); Adopt brings one back.
- Relaunch: start a session again where it left off.
- Dead: a session not running and not parked (an Available one), red in the session list; its rows dim in every pane (session list, inbox, PRs, Decisions) until it runs again.
- Fork: a new session carrying on from another's conversation.
- Shell (Alt+H): a quick shell, the person's login shell in a new terminal tab titled ⌁ <session>, in the session in context's live directory (home with none). Untracked; exit closes it. Not the old Shell: handing a session run in the wheelhouse to a Claude Code tab is Handover to Claude Code in a shell, in the session's right-click menu only, no key.
- Asked to split a chained command: a dimmed permission row (SDK sessions only). A hosted session's Bash command chaining several commands with &&, ||, ; or a new line isn't put to the person at first: the wheelhouse asks the session to run them as separate calls, so each can match its own permission rule. The same command asked again is put to the person as usual; a pipe, a quoted or heredoc &&, or anything else isn't chained.
- Permission dialog (SDK sessions only): the selected session's open permission, shown over the app after 2 seconds with no key pressed and nothing unsent in the box being typed in, oldest first ("1 of N"). Click, or Alt+Y Allow, Alt+W Always allow (only when Claude Code offers a rule), Alt+D Deny with an optional reason; Esc or Dismiss hides it until another session is selected. Enter and letters never answer it; another key the inbox has (Alt+I, Delete) dismisses it and acts as usual. Other sessions' permissions stay in the inbox only. A message sent to a session blocked on one shows `you · queued behind <ref>`.
- The coordinator's permission questions (SDK sessions only): the Coordinator is told of every other session's permission prompt as it is raised and asks it as a question in its own inbox (allow, always when offered, or deny). Answering that question, or telling it in chat, has it answer the prompt as the buttons would; it never answers one the person hasn't, and closes its question once the prompt is answered elsewhere.
- The coordinator's session controls (SDK sessions only): asked in chat, the Coordinator starts a new session in the wheelhouse ("spin me up a session to do X": a name no other session has, an existing directory, and the person's request quoted as its first prompt, the brief shown back to them) and unparks the sessions named, as Unpark does. It also relaunches, compacts, interrupts, renames (a name no other session has) and forks sessions, sets a session's send mode, model or effort, and reconnects one of its MCP servers, each as that button does and refusing what the button refuses (a relaunch mid-turn, a terminal tab's session). Like close and park, it acts only on the person's own message asking for it, and never runs a suggested command, adopts a session, opens a shell or hands one over.
- Pin: an item kept through Delete, Ctrl+A, Ctrl+Delete and autocleanse.
- Quiet (amber, a subagent's status): a running subagent with nothing new for 5 minutes and no
  tool call in flight (or past its call's own timeout plus a minute). Its session is told once
  with its last action; it clears when the subagent writes again or ends. A session changes the
  5 minutes with set_watchdog; a subagent declares a deliberate quiet spell with quiet.
- Completed: an item done with (a task done or dropped, a subagent done or failed, a PR merged or closed, a question answered, a decision seen, a doc read). Ctrl+Delete deletes them all at once (Ctrl+Z undoes it); autocleanse hides each 5 minutes after it completed (AUTOCLEANSE_MINUTES, 0 off) until Alt+V shows it.
- Session steps: what the wheelhouse tells a session at compaction, ending, resuming or a
  merged PR (command palette, Session steps).
- Compaction: in a tab, Claude Code compacting (by itself, or `/compact` typed there) shows as a
  task in the inbox ("Compact <name>: <k>k context", done once compacted) and a plain blue line
  per stage in the conversation ("Compaction: compacting"), and the session's eye is blue
  meanwhile; what you send it waits until it's done. Its items stay open throughout: read and
  answer them. A queued answer waits for Send as ever; Send now, Immediate mode or Send itself is
  held ("<name> is compacting: sent once it's done") and goes the moment the compaction ends. Its animated art shows over the middle of
  the conversation with the crew's latest line; Esc or a click hides it until the next compaction,
  and its last frame stays 8 seconds after the end.
- Tour: the guided tour, resumed with Alt+T while the title bar shows its badge.
- Doc editor: a click on a doc (an item's or a decision, in Detail or full screen) opens an
  editor below it. Ctrl+S saves to the file; the pane's title says `edited · Ctrl+S saves`
  while there are unsaved edits, and leaving them (Esc, or selecting something else) asks
  Save, Discard or Keep editing. A file changed on disk since asks Overwrite, Reload or Cancel.
  The doc's item leaving the inbox some other way (its session parked or ended elsewhere) asks
  nothing: the editor stays open, an ended session's file by its path, and Ctrl+S still saves.

## Where to look in the source

Paths are relative to the package directory, the working directory. The modules are their
own packages beside it.

- Keys, buttons, dialogs and every pane's behaviour: `tui.py` (`BINDINGS`, `DESCRIBE`,
  `BUTTONS`, the `Dialog` subclasses, `WheelhouseApp`).
- Session states and what each verb does (Relaunch, Park, Forget, Fork): `hub.py`
  (`VERBS`), `fork.py`, `adopt.py`.
- Launching a session and its command line: `launch.py`.
- Settings and how each is given (flag, `WHEELHOUSE_<KEY>`, `.env`): `features.py`.
- What sessions are told: `protocol.md`, `protocol_tab.md`, `protocol_decisions.md`,
  `steps.py`, and the MCP tools' docstrings in `mcp_server.py`.
- The store and what it keeps: `store.py`. The daemon: `daemon.py`, `connect.py`.
- Plan usage gauges: `plan_usage.py`; context and cache: `transcript_usage.py`.
- The tour and release notes: `tour.py`, `whatsnew.py`, `tutorial.py`.
- The stats, PRs and Decisions panes: the `claude_wheelhouse_stats`,
  `claude_wheelhouse_prs` and `claude_wheelhouse_design` packages, each a `pane.py`.

## What the helper is not told

SDK mode (`features.py`, `host.py`) is experimental and off for everyone but the author:
answer for sessions run as tabs. The design notes (`.plan/`) are not available: they hold
rejected options, not features.

<!-- generated: everything below is written by make facts from the code. Edit the code, not this -->

## Version

This fact sheet describes claude-wheelhouse 0.2.0.dev0.

## Keys, from the bindings (F1 lists the same)

### Everywhere

- **Ctrl+Enter or Ctrl+J**: Submit what's typed: queued, or sent at once, by the session's mode

- **Alt+S**: Send what's typed at once, whatever the mode, leaving the mode and the rest of the queue as they are (one not running: Unpark or Relaunch it and send it with the queue, asked first)

- **Ctrl+S**: Send the current session's queue (one not running: Unpark or Relaunch it and send, asked first); with text in the box, the first press asks whether you meant Ctrl+Enter, and a second sends

- **Ctrl+T**: Switch the session between Queued and Immediate

- **Ctrl+R**: Take this item's latest queued answer back into the box; with none queued, in the item list, reopen the highlighted finished item (or every marked one)

- **Ctrl+Z**: Undo the last delete, pin or reopen in the inbox: the rows come back as they stood, an open question open again (once; a running child Delete left at the top level stays there). In a text box, its own undo

- **Alt+N**: New session

- **Alt+A**: Adopt: pick a Claude Code session that isn't in the wheelhouse yet, from those on disk

- **Alt+Shift+L**: Relaunch all: every Available session (not running, not parked), and every running one on older code (⟳), not compacted first; a mid-turn one as its turn ends

- **Alt+Shift+M**: MCP servers: the session in context's, as its host last saw them, each with a button to sign in or reconnect it (a claude.ai connector in every session the wheelhouse hosts); a tab's: /mcp there

- **Esc**: Hide a compaction's art over the conversation first, then clear a text selection, then the marks, then dismiss the card of what happened while you were away, else show every session's items again

- **Alt+V**: Show or hide finished items

- **F1**: This list

- **Alt+Q**: Ask the wheelhouse: a chat that answers how-to questions about it, from its help and its source (Haiku, on your Claude Code login). Alt+Q again, or Esc, closes it; the chat is kept until you quit

- **Ctrl+L**: With a doc shown: its thread under it (split), or Doc and Thread as tabs (tabbed); kept

- **Ctrl+PgUp**: With a doc shown tabbed: the tab before

- **Ctrl+PgDn**: With a doc shown tabbed: the tab after

- **Alt+Shift+B**: With a doc shown: open it in the browser, rendered as a web page that follows the file

- **Alt+T**: The tour, while the title bar's badge shows: resume a tour quit in the middle where it was, or take what's new (Alt+T, or a click on the badge)

- **Ctrl+Q**: Quit the wheelhouse (sessions carry on without it): asked first, on No; Ctrl+Q again quits

### The buttons

- **Alt+H**: Shell: a quick shell in a new terminal tab, in the session's directory (home with none)

- **Alt+Shift+A**: Send all: every running session's queue (a dead or parked one's waits until it's relaunched or unparked)

### Moving between panes

- **Tab**: The next pane (Tab order below)

- **Shift+Tab**: The previous pane

### Either list

- **Up**: Up a row

- **Down**: Down a row

- **PgUp**: Up a page

- **PgDn**: Down a page

- **Ctrl+Home**: The first row

- **Ctrl+End**: The last row

### The session list

- **Alt+R**: Rename the highlighted session

- **Alt+L**: Relaunch it, or Unpark a parked one

- **Alt+P**: Park it, or Unpark a parked one

- **Alt+K**: Fork it: a new session carrying on from its conversation

- **Delete or Backspace**: Forget it (Stop & Forget while it's running)

### The item list

- **Delete or Backspace**: Close the highlighted question or decision, or dismiss a done task or subagent, or a doc (or every marked one but the pinned); it never reopens one: Ctrl+R does, and Ctrl+Z undoes it. On an open question, a pinned item or one with children it asks first (once for marked rows), saying how many are still open or unread, then takes them all but the pinned

- **Ctrl+Space**: Mark or unmark the highlighted row

- **Ctrl+A**: Mark every finished (dimmed) row shown but the pinned, for Delete to clear them together

- **Ctrl+Delete**: Delete every completed item in the inbox (done, answered, seen, merged), those hidden after a while included, but the pinned, at once with no question: Ctrl+Z brings them all back. One with a child still under way is kept

- **Alt+P**: Pin the highlighted item (📌), or clear its pin: Ctrl+A and Delete leave a pinned item

- **Shift+Up**: Extend the marks up

- **Shift+Down**: Extend the marks down

### The card of what happened while you were away

- **Enter**: Jump to the line's item, or its session, as an inbox row does (seeing the card marks nothing seen)

- **Esc**: Dismiss the card of what happened while you were away

### An answer box

- **Ctrl+Enter or Ctrl+J**: Submit what's typed: queued, or sent at once, by the session's mode

- **Ctrl+A**: Select all of it, to copy

- **PgUp**: Scroll the conversation (or the thread) up a page

- **PgDn**: Scroll it down a page

- **Up**: While an emoji code is typed, choose the suggestion before (Tab or Enter takes it); else up a line

- **Down**: While an emoji code is typed, choose the next suggestion; else down a line

### The conversation pane

- **Ctrl+A**: Select all of it, to copy

### An item opened full screen

- **Esc**: Back to the inbox; with the doc's editor open, close it first

### A doc opened full screen

- **Esc**: Back to the inbox; with the doc's editor open, close it first

### A doc's editor

- **Ctrl+Enter or Ctrl+J**: Show the edits rendered in the doc above; in Immediate mode, save them too

- **Ctrl+S**: Save the doc to its file; never sends the session's queue

- **Esc**: Close the editor, asking first with unsaved edits: Save, Discard or Keep editing

### The helper (Alt+Q)

- **Alt+Q**: Close the helper, keeping the chat

- **Alt+N**: New chat: the helper forgets this one

### The PRs pane

- **Alt+O**: Mine or all

- **Alt+R**: Fetch now

### Tab order

Tab goes round the session list, the card of what happened while you were away while it shows, the items, the answer box, a tour box's Next while one shows, then every button shown, in reading order, then the stats pane's zoom's - and + and its session info ⓘ (with a session selected; Enter or Space presses the one with the focus), and Shift+Tab back. A click in the conversation puts focus in the answer box, and Ctrl+Enter leaves it there; PgUp and PgDn in the box scroll the conversation. A click on a button leaves focus where it was, and each has a key. An item opened full screen goes the same way: its answer box, then its buttons; a click in its thread puts focus in the box, where PgUp and PgDn scroll the thread. A doc shown in the inbox takes the answer box's place, and a click on it focuses it: Up, Down, PgUp, PgDn, Home and End scroll it. A focused button that is disabled or hidden (Send, once sent) gives focus to the answer box. Send from a list leaves focus in the list.

### Mouse

Click selects a row; in the session list, a click on the selected session or the list's title past its columns unselects it, for all sessions' items, as Esc does. A click on a column header sorts by it. Ctrl+click marks rows and Shift+click a range (Windows Terminal may keep Shift+click for itself: Ctrl+Space and Shift+Up/Down do the same), and Ctrl+A every finished row; then Delete or Backspace closes them together, the highlight going to the row above the topmost one taken, and Ctrl+R reopens the finished ones (Ctrl+Z undoes either). An item with children (its subagents and docs, under it) has a - at the right-hand end of its row: a click there hides them, and the + it becomes shows them again. A click on a doc opens its editor below it there, as a click on it moves it while it's open. A click on a line of the card of what happened while you were away jumps to it, and its ✕ dismisses it. A click on a row's first column pins it (📌) or clears its pin, as Alt+P does. A click on an emoji suggestion under the answer box takes it in place of the code typed. A click on the 🔍 at the inbox's top right opens its search, as typing in the inbox does. A click on the ✕ at the top right of a compaction's art hides it until the next compaction, as Esc does. A click on an item's id in Detail (a doc, a conversation, a thread) goes to that item of the same session. A click on the ⓘ at the stats pane's top right opens the selected session's info: its id (C copies it), user and machine, directory, branch, model, mode, start, transcript and its MCP server, flagged when stale. Double-click selects a word, but on what Detail shows (an item, a doc) it opens it full screen, as Enter on its inbox row does, and on a full-screen item's thread or doc it goes back, as Esc does. Right-click on a session in the session list selects it and opens a menu of its buttons; elsewhere right-click copies the selection, or with none pastes into the answer box, as a terminal does. Drag the lines between the panes to resize them (they light up under the pointer); the sizes are kept for next time, and a double-click on a line puts its default back. Drag a pane by its title onto another to swap the two (Esc cancels); Reset layout, in the command palette (Ctrl+P), puts every pane and line back; Session steps there has what the wheelhouse tells a session at each event.

### Buttons

The buttons under the session list act on the session highlighted there, and only those that apply show: Rename on a running one, Relaunch (Unpark on a parked one), Forget (Stop & Forget on a running one) and Fork on any, and Park on one that isn't parked; then Mode, and Send on one that isn't dead. Hover over one for what it does, and its key is in brackets below. New, Adopt and Relaunch all are keys in the footer. An item opened full screen has Mode, Send and the rest in its bar, for its own session. Ctrl+S and Ctrl+T act on the same session: highlighting an item highlights its session there. Shell shows always, and with none selected opens in your home directory.

- Mode (Ctrl+T): the session's send mode, Queued or Immediate

- Send (Ctrl+S): send the session's queued answers as one message; its caption counts them

- Send all (Alt+Shift+A), above the footer: send every running session's queue; a dead or parked one's waits until it's relaunched or unparked

- Shell (Alt+H, from anywhere): a quick shell in a new terminal tab, in the session in context's directory (where it works now), or home with none; exit or Ctrl+D closes it

- Run (on a command a session suggested): opens it in a box you can edit, with whether its output goes back to the session; Run there (Ctrl+Enter) runs it in a new terminal tab in the session's directory, the output queued or sent by the session's mode, and with the output ticked, Run, send now (Alt+S) sends it at once. Disabled while it runs; back if the run fails

- Relaunch / Unpark (Alt+L in the session list): start the session again where it left off, stopping it first if it's running (asked only if it's mid-turn); on a parked one, Unpark (Alt+P too)

- Rename (Alt+R in the session list): the session's name in the wheelhouse

- Fork (Alt+K in the session list): a new session, "<name> (fork)", carrying on from this one's conversation so far, which carries on too. Ticked items move to it; in a linked git worktree, it works in a new one on a new branch from the last commit (uncommitted changes stay behind), or this one

- Park (Alt+P in the session list): a running session writes its handoff notes into its items, then stops; it stays, dimmed, at the foot of the list, its items off the inbox, until Unpark. Off while it's asked; on again after 30 s, pressed again to cancel it

- Stop & Forget, or Forget (Delete or Backspace in the session list): a running session asks first, Let it know (Alt+L: it does its own end steps, then stops) or Just stop it (Alt+J: stopped now, told nothing), the first by default while its prompt cache is warm, the second once cold, as its end steps would re-read its whole context; its wheelhouse data is deleted either way, queued answers with it. One not running is deleted at once, once you confirm. Adopt brings a forgotten one back. Off while it's asked; on again after 30 s, pressed again to cancel it

### Searching the inbox

Any character typed in the item list (no modifier) opens the inbox's search with it typed, as the 🔍 at the inbox's top right does: the selected session's items, or every session's with none selected, matched on id and title as you type. Up and Down move the highlight, Enter or a click goes to the item; Tab reaches Show hidden (Space flips it), which takes in the items off the inbox too. Esc closes it, back to the inbox.

### Sending

**Queued** (the default): Ctrl+Enter holds each answer until Ctrl+S (or Send) sends the session's queue as one message, so related answers arrive together; ✉ counts what's queued. A session not running: Ctrl+S or Alt+S asks to Unpark (a parked one) or Relaunch it and send, its queue and the box's answer its first prompt; Send all leaves its queue. Ctrl+S with text in the box first asks "Did you mean Ctrl+Enter?": a second Ctrl+S within a few seconds, the text unchanged, sends the queue. Alt+S sends just the answer in the box at once, leaving the queue and the mode as they are. **Immediate**: Ctrl+Enter (or Alt+S) sends at once. Ctrl+T switches the session's mode; Ctrl+R takes a queued answer back to edit.

### Dialogs

Esc, or a click outside the box, cancels a dialog (not the tutorial offer, which is all but outside). Enter presses the focused button; with focus on a one-line box or a checkbox, or nothing, it takes the dialog's one action (Launch, Rename, Fork, Park and the like), but in a list, a set of choices or a multi-line box it does what it does there. A dialog of several choices answers Enter only on the focused button. Tab and Shift+Tab go round its boxes and buttons. In the session info (the stats pane's ⓘ), C copies the session id.

### Tour

Esc ends the tour at any time, once you confirm, from any of its boxes or the New session it opens. While the title bar shows a badge, Alt+T, or a click on it, resumes a tour the wheelhouse quit in the middle of, or offers what's new since you last looked: a top-up showing only the new tips, pane by pane, with no demo session, then the release notes. With the wheelhouse stopped, claude-wheelhouse tutorial (make tutorial in a source checkout) offers the tutorial again at the next start.

Esc, Enter, F1 or a click outside closes this list.

## The command palette (Ctrl+P)

- **Ask the wheelhouse**: A chat that answers how-to questions about the wheelhouse, from its help and its source (Alt+Q)

- **Reset layout**: Put every pane back in its default place, and the dividers at their default sizes

- **Session steps**: What the wheelhouse tells a session when it compacts, ends, resumes or its PR merges, and the handoff it keeps

## Command line and settings (make args prints the same)

```

The app's command line args (make args). Give them to make run in ARGS, for example
  make run ARGS="--local --animation-fps 0"

--usage-mode {oneshot,persistent}  (env WHEELHOUSE_USAGE_MODE, .env USAGE_MODE=)
    how the usage bar reads /usage: a short claude -p every 5 minutes (oneshot, the
    default), or one Claude Code kept running (persistent); or WHEELHOUSE_USAGE_MODE, or
    USAGE_MODE= in a .env
--port PORT  (env WHEELHOUSE_PORT, .env PORT=)
    the local daemon's port (default 7428, or WHEELHOUSE_PORT, or PORT= in a .env):
    another for each user on the machine who runs a wheelhouse
--keepalive-hours N  (env WHEELHOUSE_KEEPALIVE_HOURS, .env KEEPALIVE_HOURS=)
    keep a quiet session's prompt cache warm for up to N hours (default 8, or
    WHEELHOUSE_KEEPALIVE_HOURS, or KEEPALIVE_HOURS= in a .env; 0 turns it off)
--step EVENT.SWITCH=on|off
    a session step's switch (steps.py), repeatable, such as pr_merged.cleanup=off; or
    WHEELHOUSE_STEP_<EVENT>_<SWITCH>, or STEP_<EVENT>_<SWITCH>= in a .env
--animation-fps N  (env WHEELHOUSE_ANIMATION_FPS, .env ANIMATION_FPS=)
    animate the title, the eyes and the stats bars N frames a second (default 10, or
    WHEELHOUSE_ANIMATION_FPS, or ANIMATION_FPS= in a .env; 0 turns animation off)
--away-hours N  (env WHEELHOUSE_AWAY_HOURS, .env AWAY_HOURS=)
    after N hours with no key press, click or scroll, show what happened meanwhile
    (default 2, or WHEELHOUSE_AWAY_HOURS, or AWAY_HOURS= in a .env; 0 turns it off)
--autocleanse-minutes N  (env WHEELHOUSE_AUTOCLEANSE_MINUTES, .env AUTOCLEANSE_MINUTES=)
    hide a completed inbox item N minutes after it completed, until Alt+V shows it
    (default 5, or WHEELHOUSE_AUTOCLEANSE_MINUTES, or AUTOCLEANSE_MINUTES= in a .env; 0
    turns it off)
--local
    run the hub in this process, without the daemon (the wheelhouse as it was before the
    daemon)
--connect HOST:PORT
    use the daemon on another machine (never started or stopped from here); its token
    from --token-file, else WHEELHOUSE_TOKEN, else asked for
--token-file PATH
    with --connect: a file holding the daemon's token

```

## Features, by release (the release notes)

### Not yet released

- A guided tour: a box beside each pane walks you through a demo session.
- Every session list column sorts: click its heading to cycle up, down and back.
- Stats has a pane of its own, under the session list.
- Each pane carries its title in its top border.
- Every dialog answers the same keys: Esc or a click outside cancels, Enter presses its main button.
- Tab goes round the session list, the inbox, the answer box and the buttons.
- make run installs when it needs to, make install fetches uv, and make args lists the app's flags.
- claude-wheelhouse modules lists the modules installed; modules disable and enable switch one off and on.
- A session can tell the wheelhouse where its repo keeps its decisions, when that isn't docs/adr (set_doc_dirs).
- A Decisions pane under the inbox lists every repo's design decisions (docs/adr), shown in Detail.
- Drag a pane by its title onto another to swap the two; Reset layout, in the command palette, puts them back.
- A click on a doc opens an editor below it; Ctrl+Enter shows the edits rendered, and Ctrl+S saves them to the file. The pane's title says when there are edits to save.
- Alt+Q asks the wheelhouse how to do something: a chat that answers from its help and its source, through Haiku on your own Claude Code login.
- The helper chat moved from Alt+G, which opens Gemini on some desktops, to Alt+Q (Q for question).
- After an update, the tour shows only what's new, pane by pane, with no demo; Esc ends it at any time, and after quitting mid-tour, Alt+T or the title bar's badge resumes it.
- A pressed button (Compact, Interrupt, Relaunch, Park, Fork...) looks busy, its caption dimmed beside a moving mark, until what it started has finished, or for 30 seconds with no word from the session.
- Pin any inbox item (📌, a click on its first column or Alt+P) and clearing the inbox leaves it; docs come pinned.
- A doc has a thread of its own: comment on it below the doc (split) or on a Thread tab (tabbed); Ctrl+L switches the two, Ctrl+PgUp and Ctrl+PgDn the tabs.
- An inbox item's ref is coloured by its kind (a task green, a question yellow, a decision purple, a PR light blue), and resting the pointer on a row, there or in the session list, shows it in full.
- A pull request a session makes shows in the inbox as its repo and PR number (repo#PR12), under the task it was made for, with GitHub's status: merged and closed ones dim. Write one that way and the wheelhouse links it.
- A GitLab merge request is a PR too, on any GitLab host: found after glab mr create, or posted with its URL, and polled with glab (its pipeline, approval and conflicts the light).
- A PR or merge request its forge says no longer exists shows as gone, dimmed with a note, instead of staying open, and is checked again hourly; Close and Merge say so rather than show a 404.
- Merge, Close and Mark ready or Make draft act on a GitLab merge request too (through glab): a merge is refused saying what stands in its way, and draft is the title's Draft: prefix.
- The PRs pane lists the open PRs your sessions made, or with M every open PR you authored, each with a traffic light for checks, review and conflicts; with a session selected, its PRs alone.
- Right-click a session in the session list for a menu of its buttons, acting on that session.
- Alt+S sends the answer in the box at once, even in Queued mode; the rest of the queue waits.
- Ctrl+S or Alt+S on a session that isn't running asks to Unpark (a parked one) or Relaunch it and send: it wakes with your message and its queue as its first prompt.
- Ctrl+S with text in the box asks whether you meant Ctrl+Enter; a second Ctrl+S sends the queue.
- A PR in the PRs pane has Open, Merge and Request review buttons, and a right-click on its row gives them as a menu: Merge asks first and says what stood in its way, and Request review asks the session that made the PR to post the request on Slack.
- Ctrl+Z in the inbox undoes the last delete, pin or reopen, an open question coming back open; Delete on an open question asks first.
- Detail, showing a PR, has its Open, Merge, Request review and Close buttons, and its failing checks, description, history and comments.
- Mark PRs in the PRs pane as in the inbox (Ctrl+click, Shift+click, Ctrl+Space, Shift+Up/Down) and act on them all; Close closes a PR unmerged, asked first, as Merge is.
- A PR's buttons that can't apply are greyed, and say why on hover (Merge on a PR awaiting review, say), and Mark ready or Make draft switches a PR between draft and ready for review.
- The wheelhouse tells a session before it ends or resumes (and, in SDK mode, compacts), so its own instructions can act, and can keep a handoff doc for it. Session steps, in the command palette, has every switch; the first press asks once.
- A running compaction's trash compactor shows over the middle of the conversation, big and animated, with the crew's latest line under it: the walls grind in, the crew dodge, sparks fly and the dianoga grabs Luke. The conversation under it keeps a plain line per stage; Esc, its ✕ at the top right or a click on it hides it until the next compaction, and its last frame stays 8 seconds. The session's notes for compaction fold to one line.
- Compaction has a second scene, picked per cycle: Star Trek's engine room, with Scotty thumping the console as the warp core races and the CONTEXT gauge falls to a sliver, Kirk pacing and Spock unmoved, and the bridge crew's lines between.
- Compaction has a third scene: Red Dwarf, with Holly's face flaking off the monitor as her MEMORY falls from three million years to three lines, Kryten panicking, Rimmer ordering Red Alert and the Cat checking his reflection, and the crew's lines between.
- Compaction has a fourth scene: Men in Black, with K's neuralyzer flooding the street white, the bystanders coming out of it blank and smiling as the WIPED readout climbs, the cover story stamped once it's done, and the agents' lines between.
- Compaction has a fifth scene: The Hitchhiker's Guide to the Galaxy, with two missiles turned into a sperm whale and a bowl of petunias and the ground rushing up as the ALTITUDE readout falls, DON'T PANIC over it all, the petunias thinking "Oh no, not again!" just before the whale lands and bursts over the lens, and the crew's lines between.
- make scene NAME=hitchhikers plays a compaction scene in the terminal as the app shows it, without compacting anything; WHEELHOUSE_SCENE=hitchhikers makes every compaction play that one.
- Compaction has a sixth scene: Indiana Jones and the Temple of Doom, with a ceiling of spikes grinding down on Indy and Short Round as the HEADROOM readout falls, Willie screaming at the bugs as she feels for the lever, and the cast's lines between.
- Compaction has a seventh scene: Wallace and Gromit's The Wrong Trousers, with Gromit laying track a piece ahead of the toy train as the TRACK left in his box falls, Wallace cheerfully oblivious, Feathers McGraw on the rear carriage, and the cast's lines between.
- Compaction has an eighth scene: Doctor Who's Flatline, with the TARDIS shrinking a size at a time with the Twelfth Doctor inside as its OUTSIDE height falls, Clara ending up carrying it in her handbag, Rigsy and the Boneless about, and the cast's lines between.
- Compaction has a ninth scene: Goldfinger's scrapyard, with Mr Solo's Lincoln squeezed towards a cube in the crusher as its LINCOLN length falls, Oddjob at the lever, Solo shouting from the sidelines, and the cast's lines between.
- The keepalive comes every 50 minutes, ahead of Claude Code's idle compaction at about 54.
- A session run in the wheelhouse that was being kept warm is compacted when the keepalive's hours run out, while its cache is warm; a tab idle-compacts then, past 150k tokens.
- Sessions keep a handoff with the write_handoff tool, shown as their handoff doc; Stop & Forget and Compact ask for one.
- After a reboot or a crash, a session that isn't running shows a red dot: Alt+L relaunches it, Alt+Shift+L relaunches every one.
- Alt+A adopts a Claude Code session you started outside the wheelhouse: exit it in its tab first.
- Ctrl+R takes a queued answer back into the box to edit it, before it's sent.
- Selecting a session narrows the inbox to its items: Esc, or a click on the selected session, shows every session's again.
- Ctrl+A in the inbox marks every finished item and Delete clears them together; Alt+V shows finished items again.
- Fork (Alt+K) carries a session on in a copy, in a new worktree, taking the items you choose.
- Stats' - and + zoom its charts out to days, and its cache line says when the next turn costs more.
- Click a block of a doc and your next comment on it quotes that block.
- Double-click what Detail shows, a doc included, to open it full screen, and double-click again to go back. A single click keeps its own job, such as editing a doc.
- Alt+Up and Alt+Down reorder rows; drag a splitter to resize panes, and double-click it to reset.
- Every key has a modifier, so a letter typed in the answer box is always just typed, and the app's own keys work from there: Ctrl+Q quits, F1 lists the keys, Alt+N is New session.
- With no session selected, the inbox lists each session's conversation (💬, named after the session) at the top, and orders its items by session name within each status.
- Emoji suggestions take a click: type :star and click the one you want, or choose it with Up and Down and take it with Tab or Enter.
- Ctrl+Delete in the inbox deletes every completed item at once, but the pinned, with no question: Ctrl+Z brings them all back.
- A completed item leaves the inbox 5 minutes after it completed (AUTOCLEANSE_MINUTES in a .env, 0 for never); Alt+V shows it again.
- Back after two hours or more away, a card at the top of the inbox says what happened meanwhile: what needs you, what landed, which sessions went quiet and what was decided. Esc dismisses it.
- The ⓘ at the stats pane's top right shows the selected session's info: its id (C copies it), user, machine, branch, model, transcript, and its MCP server's code, flagged when it needs a relaunch.
- Every compaction, in a tab too, is a task in the inbox that follows it to done, failed or dropped, and the conversation shows a line for each of its stages.
- Park, Stop & Forget, Relaunch, Handover, New session, Adopt and a fork's new session keep it blue from the press until done: sends and other operations wait, queueing stays open, Interrupt aborts it, and one that can't finish in time is called off with a warning.
- A dead session (not parked) keeps its red dot, and its rows dim everywhere: its session list row, its inbox items and conversation, its PRs (their lights kept bright) and the decisions only it looks at.
- Shell (Alt+H, from anywhere) opens a quick shell in a new terminal tab, in the directory the session in context works in now, or home. Handing a session run in the wheelhouse to a Claude Code tab is now Handover to Claude Code in a shell, in its right-click menu.
- A session can suggest a shell command for you to run: a C item with a Run button that opens it in an editable box and runs it in a new terminal tab, sending the output back if you tick it.
- A command item waits like an open question, yellow and at the top, until you run it; then it shows how the run ended: run, with Run gone, or failed in red, with the exit code (and the output's last lines, when it was captured) and Run kept to try again.
- Run on a command item is disabled from the moment you run it until the run ends, in every app attached: it shows as running, and Run comes back only if the run fails, or its tab closes before it ends.
- With Send the output back ticked, the Run dialog adds Run, send now (Alt+S): it runs the command and sends the output at once, whatever the session's mode, rather than into its queue.
- An app whose daemon was replaced under it by an update says so in its title, to quit and restart it, rather than reconnecting for ever.
- The Decisions pane follows the selected session, as the PRs pane does: its repo's decisions alone, or a line saying it has none; with no session selected, every repo's.
- Search the inbox by id or title: click the 🔍 at its top right, or just type while it has focus. Show hidden takes in the items off the inbox too; Enter or a click goes to the item.
- An item's id in Detail (T3, Q25, PR276 in a doc, a conversation or a thread) is a link: a click goes to that item of the same session, as a search's pick does.
- Ctrl+Q asks before quitting, on No, so a slip for Alt+Q quits nothing; Ctrl+Q again quits.
- A running subagent quiet for 5 minutes (or past its tool call's own timeout) shows quiet, in amber, and its session is told once, naming it and its last action. A session can change the 5 minutes (set_watchdog); a subagent can declare a quiet spell of its own (quiet).
- A session is told its context size as it passes 200k tokens and every 100k after, once each until it compacts: the cue to compact at its next natural break (in a tab, to suggest /compact to you). Told only during a turn, never waking an idle session, and never for what it was already past when the wheelhouse started.
- A session whose wheelhouse MCP server started on older code than the wheelhouse's (a pull and a restart since) shows ⟳, needs relaunch, and Relaunch all (Alt+Shift+L) now stops and starts it again too: so a pull, a restart and Relaunch all land every session on the new code.
- MAX_CORES caps the CPUs the app, the daemon and every session they launch may use, with all they start, so other work on the machine keeps the rest (Linux).
- A PR shows the branch it merges into and its own, as target <= source, when you hover over it (in the PRs pane or the inbox) and in Detail.
- Alt+Shift+B (Browser, in the footer while a doc shows) opens the doc in your browser, rendered as a web page with its tables, code and mermaid diagrams, which reloads itself as the file changes.
- Ask a session to prune its inbox and it removes its own obsolete docs, decisions, PRs, commands and finished tasks, as your Delete would, leaving one done task that names what went and why. It never takes a question, running work, anything you pinned or anything you're awaiting a reply on. Alt+V then Ctrl+R brings any back.
- The models on offer come from your own Claude Code, so a new model (Opus 5.6, say) appears without a wheelhouse update. A session already on an older model keeps it.
