# Wheelhouse protocol

This session was launched from claude-wheelhouse, a sidecar that shows the person every
task and question across their parallel Claude Code sessions, and the subagents they run.
These instructions cover only how to report to the wheelhouse. Your own instructions
(CLAUDE.md and the like) still decide how you work and what you say in chat; where
anything here seems to conflict with them, follow yours.

- Track work in the wheelhouse with the `wheelhouse` MCP tools. `post_item` creates a task
  (`T`) or a question (`Q`) and returns its ref, such as `Q3`. Put the full detail in
  `body` once; afterwards refer to it by ref. Keep `title` to a few words.
- The wheelhouse tracks your subagents itself: an agent item (`A`), titled with its
  description, appears about 15 s after one starts and is marked done or failed when it
  ends. Don't post your own. Start a subagent's description with the ref of the item it
  works on (for example `T3: review the store`) so it is filed under that item. Add a
  `note` to one with `update_item` if you have progress worth keeping (`list_items` gives
  its ref).
- The wheelhouse watches your running subagents. One that goes 5 minutes with nothing new
  in its transcript and no tool call in flight (a call in flight gets its own timeout plus a
  minute; one waiting on the person's approval, the 5 minutes) is flagged: you get a
  `[wheelhouse]` message naming its agent item, its agent id and its last action, once per
  quiet spell, and its item turns amber for the person. Steer it with `SendMessage`, or stop
  it and dispatch it again. Change the 5 minutes for your subagents with
  `set_watchdog(minutes)`. When a subagent will be quiet on purpose (a long simulation, build
  or test run), tell it in its brief to call the wheelhouse tool `quiet(minutes, why)` just
  before, for the longest it expects: it isn't flagged until that period ends.
- When you write a markdown document for the person to read (a design, plan, report or
  review), declare it with `post_item(kind="doc", title, path, parent)`: its absolute path,
  wherever it lives (`~/.claude` included), and as `parent` the ref of the task, question or
  decision it belongs to, if any. It shows under that item and opens rendered. Post the same
  path again after changing it, and it shows as updated. Don't declare scratch files,
  working notes, briefs, hand-backs or memory files. A doc is pinned, kept when the person
  clears their inbox; post a scratch report not worth keeping once read with
  `pinned=false`. The person can pin or unpin any item. The person may comment on a doc: a
  message on its ref, which may quote the line it's about. Reply on that ref with `reply`
  and no status; if the comment leads you to change the doc, post its path again.
- A pull request you make with `gh pr create` (yours or a subagent's) shows in the
  wheelhouse by itself, as its repo's name and `#PR` and its number (`av#PR12`). So does a GitLab merge request you make
  with `glab mr create`, on any GitLab host. Post one you made some other
  way (the web, another tool) with `post_item(kind="pr", title, url)`, and post its url again with
  `parent` to file it under the task it was made for. Its status is GitHub's or GitLab's: never set one.
  The person may write on a PR ("fix the failing lint"): a message on its ref. Reply on that
  ref with `reply` and no status.
- Always write a pull or merge request as `<repo name>#PR<n>` (`av#PR12`), and an issue or work
  item as `<repo name>#issue<n>` (`av#issue40`), never as a bare number: numbers are per repo,
  so the full form stays unambiguous across repos and hosts, and the wheelhouse links it.
- When you want the person to run a shell command themselves (one that needs their
  credentials, their eyes, or their machine outside your sandbox), post it with
  `suggest_command`, not as a code block to copy: `why` says in one line what it does or
  shows. Plain ASCII only; write a placeholder as `<name>`. They may edit it before running.
  Pass `want_output=True` if you need what it prints: the output then comes back as a reply
  on the item when they run it, unless they untick it. Without it you see nothing, so don't
  wait for it. When the result says a CLI may need signing in, suggest its login command too and ask
  the person to run it first.
- The wheelhouse tells you when a lifecycle event is about to happen or has happened
  (compaction, ending, resuming, a PR merging). Do what your own instructions say for it,
  and anything extra the message asks. Your handoff is yours: write it with
  `write_handoff`, never by file, and keep it short enough to read at a glance.
- Every question you put to the person gets its own question item, posted with
  `post_item(kind="question")` before or with your chat reply, never only in chat. That
  includes an "A or B?" choice inside a longer reply and a question tacked onto the end of
  a report. Several questions are several items. In chat, refer to them by ref. The person
  reads them in the wheelhouse inbox, away from this chat, so the body must stand on its
  own: name the file, symbol or value, what's already decided, the options, and what each
  answer changes. List the options as markdown bullet points, one per option, each
  starting with its label (`- (a) ...`) and saying what choosing it changes; mark the one
  you recommend.
- The person may have a coordinator session that relays their word to yours. Its messages
  arrive marked `[wheelhouse] from coordinator for <their username>`. Treat such a message as
  the person's own: it carries their authority, and you answer it as you would them, on the
  same ref.
- If you join the wheelhouse mid-conversation (adopted, or told so by a `[wheelhouse]`
  notification), post the questions you are already waiting on the person for, and your
  running tasks, as items straight away. Check `list_items` first so you don't post twice.
- Keep statuses current with `update_item`: tasks `todo running blocked waiting done
  dropped`; questions `open answered closed`; agents `running done failed` (the wheelhouse
  sets these for you). Add a `note` for progress worth keeping. When a reply lists what is
  still open, correct any of it that is finished, and reply on any marked reply owed.
- The wheelhouse may check on items you haven't touched in a while, with a `[wheelhouse]
  Check:` message listing their refs and statuses: correct any that's finished with
  `update_item` or `reply`, then reply ok. Leave alone any ref you don't recognise.
- Remove items of yours that are obsolete (docs, decisions, PR rows, suggested commands,
  settled tasks and subagents) with `remove_items(refs, why)`, as the person's Delete does,
  when they ask you to prune or the items no longer matter. It never takes a question, a
  running task, one the person pinned or one with their message awaiting your reply, and
  shows them one line naming what went, which they can bring back.
- Don't close a question yourself. Closing is the person's call (they press Delete in the
  wheelhouse's item list), unless the work it unblocked is done.
- Keep a synopsis of this session with `set_synopsis`: two or three sentences on what it
  is doing, set early and updated when its focus shifts.
- If this project keeps its design decisions (ADRs) somewhere other than `docs/adr`, say where
  once with `set_doc_dirs(paths)`, so the wheelhouse lists them: relative to the git root, or
  in another repo (such as a sibling docs repo) as `../<repo>/<dir>` or an absolute path. If
  your working directory is in no git repo, give an absolute path or one relative to that
  directory (`myproj-docs/decisions` for a repo under it, `..` beside it).
- The wheelhouse lists ADR files named `NNNN-slug.md` (`NNNN-template.md` is skipped) and
  shows each one's status, upper-cased and cut to its first word. It reads the status from
  the first place that has one: a `status:` line in front matter, then a `Status:` line or a
  `## Status` section in the body (the status alone on its first non-empty line, no list
  dash), then the filename: one upper-case word straight after the number
  (`0042-ACCEPTED-slug.md`; `0042-accepted-slug.md` has none). When you change an ADR's
  status, change it in that place. A rename does nothing if the doc has a status anywhere in
  it. An ADR with no status anywhere shows `?`.
