import json
import os
import subprocess
from pathlib import Path

import pytest

from claude_wheelhouse import launch


def row(**over):
    return {"id": "abc-123", "name": "demo", "ticket": "#7", "brief": "fix it", "cwd": "/home/u/repo", "adopted": 0} | over


@pytest.mark.parametrize("over, title, cwd, desc", [
    ({}, "demo", "/home/u/repo", "named session"),
    ({"name": ""}, "repo", "/home/u/repo", "falls back to the directory name"),
    ({"name": "a;b", "cwd": "/x;y"}, "a,b", r"/x\;y", "semicolons can't split the wt command"),
    ({"name": "fish & chips"}, "fish  chips", "/home/u/repo", "cmd metacharacters dropped from the title"),
])
def test_wt_argv(over, title, cwd, desc):
    argv = launch.wt_argv(row(**over), python="/py", distro="Ubuntu", user="u", shell="/bin/zsh")
    assert argv[:8] == ["cmd.exe", "/c", "wt.exe", "-w", "wheelhouse-u", "new-tab", "--title", title], desc
    assert argv[argv.index("--cd") + 1] == cwd, desc
    # not exec'd: a stop's 143 or 137 exits 0 and closes the tab; any other code is kept
    # each `;` escaped for wt.exe, which unescapes it for the shell
    assert argv[-4:] == ["--", "/bin/zsh", "-lic", r"/py -m claude_wheelhouse run abc-123 --nice 10\; "
                         r"rc=$?\; if [ $rc -eq 143 -o $rc -eq 137 ]\; then exit 0\; fi\; exit $rc"], desc
    assert not launch.CMD_META & set(argv[-1]), f"{desc}: cmd.exe would act on its own operators"
    assert ";" not in argv[-1].replace(r"\;", ""), f"{desc}: a bare ; would split wt.exe's command line"


@pytest.mark.parametrize("over, resume, has, lacks, last, desc", [
    ({}, False, ["--session-id", "-n"], ["--resume"], "Ticket: #7\n\nfix it", "first launch takes the brief"),
    ({}, True, ["--resume", "-n"], ["--session-id"], None, "restore resumes without the brief"),
    ({"name": "", "ticket": "", "brief": ""}, False, ["--session-id"], ["-n"],
     "Session started from the wheelhouse. Wait for instructions.", "bare launch"),
    ({"adopted": 1}, True, ["--resume", "--system-prompt-snapshot"], ["--session-id"], None,
     "an adopted session renders the prompt fresh, so it sees the protocol"),
    ({"adopted": 1, "name": "demo (fork)"}, True, ["--resume", "--system-prompt-snapshot"], ["--session-id"], None,
     "a fork (a row made for its copy's id, as adopted) renders it fresh: the copy carries the parent's"),
])
def test_claude_argv(over, resume, has, lacks, last, desc):
    argv = launch.claude_argv(row(**over), python="/py", resume=resume)
    for flag in has:
        assert flag in argv, desc
    for flag in lacks:
        assert flag not in argv, desc
    assert ("--system-prompt-snapshot" in argv) == bool(over.get("adopted")), desc
    if last:
        assert argv[-1] == last, desc
    mcp = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["wheelhouse"]
    assert mcp["env"]["WHEELHOUSE_SESSION_ID"] == "abc-123"
    assert argv[argv.index("--plugin-dir") + 1] == str(launch.PLUGIN_DIR)


@pytest.mark.parametrize("user, window, desc", [
    ("doug", "wheelhouse-doug", "a user's tabs gather in a window of their own"),
    ("tfu", "wheelhouse-tfu", "another user's in another"),
    ("doug_2-x", "wheelhouse-doug_2-x", "letters, digits, - and _ kept"),
    ("d.lindsay", "wheelhouse-d-lindsay", "anything else becomes -"),
    ("a&b;c", "wheelhouse-a-b-c", "nothing cmd or wt would read as more than a name"),
])
def test_window_name(user, window, desc):
    assert launch.window_name(user) == window, desc


def test_wt_argv_refuses_cmd_metacharacters_in_the_directory():
    with pytest.raises(ValueError, match="can't launch"):
        launch.wt_argv(row(cwd="/home/u/a&b"), python="/py", distro="Ubuntu", user="u", shell="/bin/bash")


def test_transcript_exists(tmp_path):
    (tmp_path / "-home-u-repo").mkdir()
    (tmp_path / "-home-u-repo/abc-123.jsonl").write_text("{}")
    assert launch.transcript_exists("abc-123", tmp_path)
    assert not launch.transcript_exists("other", tmp_path)


def test_open_tab_refuses_a_running_session(store, sid, monkeypatch):
    monkeypatch.setattr(launch.liveness, "is_alive", lambda *a: True)
    with pytest.raises(RuntimeError, match="already running"):
        launch.open_tab(store, sid)


def test_a_brief_starting_with_a_dash_is_not_read_as_an_option():
    """`claude "-x"` fails with "unknown option" (review #3)."""
    argv = launch.claude_argv(row(ticket="", brief="- first\n- second"), python="/py", resume=False)
    assert not argv[-1].startswith("-") and argv[-1].endswith("- first\n- second")


def test_run_registers_its_own_pid_before_exec(store, sid, tmp_path, monkeypatch):
    """The pid survives exec, so it is Claude's: no gap before the MCP server starts (review #1)."""
    class Exec(Exception):
        pass

    def fake_exec(*a):
        raise Exec
    monkeypatch.setattr(launch.os, "execvpe", fake_exec)
    monkeypatch.setattr(launch, "transcript_exists", lambda sid: False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(Exec):
        launch.run(sid)
    row_ = store.session(sid)
    assert row_["claude_pid"] == launch.os.getpid()
    assert launch.liveness.is_alive(row_["claude_pid"], row_["claude_start"], row_["boot_id"])


@pytest.mark.parametrize("line, steps, desc", [
    ([], [10], "the default: Claude Code runs at 10, below the app (#385)"),
    (["--nice", "4"], [4], "the level the launcher put on run's line"),
    (["--nice", "0"], [], "0: left at the app's priority"),
])
def test_run_lowers_priority_before_exec(sid, tmp_path, monkeypatch, reniced, line, steps, desc):
    """The tab's own process lowers itself, so Claude Code, its exec, starts there: wt.exe
    and wsl.exe start the tab, and nothing the app runs is its parent."""
    from claude_wheelhouse import cli
    seen = []
    monkeypatch.setattr(launch.os, "execvpe", lambda *a: seen.append(list(reniced)))
    monkeypatch.setattr(launch, "transcript_exists", lambda sid: False)
    monkeypatch.setattr(launch.sys, "argv", ["claude-wheelhouse", "run", sid, *line])
    monkeypatch.chdir(tmp_path)
    cli.main()
    assert seen == [steps], desc


def test_a_tabs_claude_code_runs_niced(store, sid, tmp_path, monkeypatch):
    """End to end, without a terminal: the tab's command line, as a shell runs it in the tab
    (wt_argv, iterm_argv), execs a stand-in claude that reports its own nice level."""
    import os
    import subprocess
    import sys
    bin_dir, said = tmp_path / "bin", tmp_path / "ni"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text(f"#!/bin/sh\nps -o ni= -p $$ > {said}\n")
    (bin_dir / "claude").chmod(0o755)
    start = os.getpriority(os.PRIO_PROCESS, 0)
    level = max(7, start)   # never raised: a run already below 7 stays where it is
    env = {k: v for k, v in os.environ.items() if not k.startswith("WHEELHOUSE_")}
    # as in a tab: none of the app's WHEELHOUSE_* reaches it, as wt.exe and wsl.exe hand none on
    env |= {"WHEELHOUSE_DB": str(store.path), "PATH": f"{bin_dir}:{env['PATH']}",
            "PYTHONPATH": str(Path(launch.__file__).parent.parent)}
    monkeypatch.setenv("WHEELHOUSE_NICE", "7")   # the app's own setting
    line = launch.run_line(store.session(sid), sys.executable)
    assert "--nice 7" in line
    done = subprocess.run(["/bin/sh", "-c", line], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert int(said.read_text()) == level


def test_open_tab_logs_the_launcher_output(store, sid, monkeypatch):
    """A failing cmd.exe or wt.exe (osascript on macOS) must leave a trace (review #11)."""
    calls = []
    monkeypatch.setattr(launch.liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    launch.open_tab(store, sid)
    (argv, kw), = calls
    assert kw["stdout"].name == str(store.path.parent / "launch.log")
    assert kw["stderr"] == launch.subprocess.STDOUT
    assert f"launching {argv[0]}" in (store.path.parent / "launch.log").read_text()


def test_open_tab_refuses_a_session_that_is_still_starting(store, sid, monkeypatch):
    """Round-2 #5: a double press must not open two tabs before the first registers."""
    calls = []
    monkeypatch.setattr(launch.liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda argv, **kw: calls.append(argv))
    launch.open_tab(store, sid)
    with pytest.raises(RuntimeError, match="starting"):
        launch.open_tab(store, sid)
    assert len(calls) == 1


def test_two_runs_racing_exec_claude_once(store, sid, tmp_path, monkeypatch):
    """Round-2 #5: run()'s check and register are one compare-and-set."""
    import threading
    import time
    execs, exits = [], []
    real_alive = launch.liveness.is_alive

    def slow_alive(*a):
        alive = real_alive(*a)
        time.sleep(0.3)   # widen the window between check and register
        return alive
    monkeypatch.setattr(launch.liveness, "is_alive", slow_alive)
    monkeypatch.setattr(launch.os, "execvpe", lambda *a: execs.append(a))
    monkeypatch.setattr(launch.os, "chdir", lambda d: None)
    monkeypatch.setattr(launch, "transcript_exists", lambda sid: False)

    def go():
        try:
            launch.run(sid)
        except SystemExit as e:
            exits.append(str(e))
    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(execs) == 1 and len(exits) == 1 and "already running" in exits[0]


def test_protocol_shows_everything_a_session_receives(db_file):
    from claude_wheelhouse import mcp_server, monitor, steps
    text = launch.injected(sdk=True)
    skill = (launch.PLUGIN_DIR / "skills/wheelhouse/SKILL.md").read_text()
    parts = [(launch.PROTOCOL, "protocol.md verbatim"), (skill, "the skill verbatim"),
             (mcp_server.server.instructions, "MCP server instructions"),
             *((t.__doc__.strip(), f"tool {t.__name__}") for t in mcp_server.TOOLS),
             *((t, "monitor request notice") for t in monitor.REQUEST_TEXT.values()),
             *((t, "a session step's announce") for t in steps.ANNOUNCE.values()),
             *((t, "a session step's add-on") for a in steps.ADDONS.values() for t in a.values()),
             ("--append-system-prompt", "launch flags"), ("--plugin-dir", "launch flags"),
             ("--mcp-config", "launch flags")]
    for part, desc in parts:
        assert part in text, desc
    assert {t.__name__ for t in mcp_server.TOOLS} == {
        "post_item", "update_item", "reply", "set_synopsis", "set_doc_dirs", "get_input", "list_items", "park_session", "end_session", "write_handoff", "request_compact",
        "request_mcp_signin", "suggest_command", "set_watchdog", "quiet", "remove_items",
        # the coordinator's alone (#413)
        "list_sessions", "list_all_items", "read_item", "read_conversation", "send", "flag", "unflag", "tidy",
        "send_queue", "close_session", "park_sessions", "create_session", "unpark_sessions", "answer_permission",
        # the rest of a session's controls (#428)
        "relaunch_sessions", "compact_session", "interrupt_session", "rename_session", "set_send_mode",
        "set_model", "set_effort", "fork_session", "reconnect_mcp"}
    assert launch.PROTOCOL_COORDINATOR in text, "the coordinator's protocol"


@pytest.mark.parametrize("env_shell, pw_shell, expected, desc", [
    ("/bin/zsh", "/bin/sh", "/bin/zsh", "$SHELL wins"),
    ("", "/usr/bin/fish", "/usr/bin/fish", "falls back to the passwd entry"),
    ("", "", "/bin/bash", "falls back to bash"),
])
def test_login_shell(monkeypatch, env_shell, pw_shell, expected, desc):
    monkeypatch.setenv("SHELL", env_shell)
    monkeypatch.setattr(launch.pwd, "getpwuid", lambda uid: type("pw", (), {"pw_shell": pw_shell}))
    assert launch.login_shell() == expected, desc


@pytest.mark.parametrize("resuming, notice, notices, desc", [
    (True, True, 1, "a tab resuming a conversation (adopt, Restore, relaunch) asks it to post its open work"),
    (False, True, 0, "a fresh session has no open work to post"),
    (True, False, 0, "a fork resumes its copy, but is told otherwise (fork.opening)"),
])
def test_open_tab_sends_the_join_notice_only_on_resume(store, sid, monkeypatch, resuming, notice, notices, desc):
    monkeypatch.setattr(launch.liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda argv, **kw: None)
    monkeypatch.setattr(launch, "transcript_exists", lambda sid: resuming)
    launch.open_tab(store, sid, notice=notice)
    got = [(m["kind"], m["body"]) for m in store.pending(sid)]
    assert got == [("notice", launch.JOINED_TEXT)] * notices, desc


@pytest.mark.parametrize("env, has_decisions, desc", [
    (None, True, "the decisions section is on by default"),
    ("1", True, "on when asked"),
    ("0", False, "WHEELHOUSE_DECISIONS=0 leaves it out, for the priming A/B test"),
])
def test_decisions_section_is_separable(monkeypatch, env, has_decisions, desc):
    if env is None:
        monkeypatch.delenv("WHEELHOUSE_DECISIONS", raising=False)
    else:
        monkeypatch.setenv("WHEELHOUSE_DECISIONS", env)
    text = launch.protocol()
    assert text.startswith("# Wheelhouse protocol"), desc
    assert ("## Decisions" in text) == has_decisions, desc
    assert "This section is about reporting, not deciding" in launch.DECISIONS


@pytest.mark.parametrize("over, resume, flags, desc", [
    ({"model": "claude-haiku-5-5", "effort": "low"}, False, ["--model", "claude-haiku-5-5", "--effort", "low"],
     "a new session launches as chosen"),
    ({"model": "claude-haiku-5-5", "effort": "low"}, True, ["--model", "claude-haiku-5-5", "--effort", "low"],
     "a resume passes both again: it would drop a live effort change"),
    ({"model": None, "effort": "xhigh"}, True, ["--effort", "xhigh"], "only what is set"),
    ({"model": None, "effort": None}, True, [], "an adopted session with neither runs as it did"),
    ({}, True, [], "a row with no such columns (older code's, or a dict)"),
])
def test_claude_argv_passes_model_and_effort(over, resume, flags, desc):
    argv = launch.claude_argv(row(**over), python="/py", resume=resume)
    given = [a for i, a in enumerate(argv) if a in ("--model", "--effort") or argv[i - 1] in ("--model", "--effort")]
    assert given == flags, desc


def test_the_shell_hand_over_and_restore_take_the_columns(store, monkeypatch):
    """open_tab, which Restore, Relaunch, Adopt and a host's shell hand-over all use, builds
    its claude command from the row: the run in the tab reads it again."""
    sid = store.create_session("/tmp", runner="sdk", model="claude-opus-5-5", effort="max")
    argv = launch.claude_argv(store.session(sid), python="/py", resume=True)
    assert argv[argv.index("--model") + 1] == "claude-opus-5-5" and argv[argv.index("--effort") + 1] == "max"


PARENT = {"CLAUDECODE": "1", "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDE_CODE_ENTRYPOINT": "cli",
          "CLAUDE_CONFIG_DIR": "/home/u/.claude-alt", "PATH": "/usr/bin"}


def launched_env(path, store, sid, monkeypatch, tmp_path):
    """The environment each launch path hands on, run with a parent session's in os.environ."""
    seen = []
    monkeypatch.setattr(launch.liveness, "is_alive", lambda *a: False)
    monkeypatch.setattr(launch, "transcript_exists", lambda sid: False)
    if path == "run":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(launch.os, "execvpe", lambda file, argv, env: seen.append(env))
        launch.run(sid)
    elif path == "tab":
        monkeypatch.setattr(launch.subprocess, "Popen", lambda argv, **kw: seen.append(kw["env"]))
        launch.open_tab(store, sid)
    else:
        store.set_runner(sid, "sdk")
        monkeypatch.setattr(launch.subprocess, "run", lambda argv, **kw: seen.append(kw["env"]))
        launch.open_host(store, sid)
    return seen[0]


@pytest.mark.parametrize("path, desc", [
    ("run", "a tab's run execs claude without the parent session's variables"),
    ("tab", "wt.exe is started without them"),
    ("host", "an SDK host is started without them, so the claude it runs never sees them"),
])
def test_every_launch_scrubs_a_parent_sessions_environment(path, desc, store, sid, monkeypatch, tmp_path):
    for key, value in PARENT.items():
        monkeypatch.setenv(key, value)
    env = launched_env(path, store, sid, monkeypatch, tmp_path)
    assert not [k for k in env if k.startswith("CLAUDE") and k not in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS")], desc
    assert env.get("CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS", "150000") == "150000", f"{desc}: a tab idle-compacts at the keepalive's line"
    assert env["CLAUDE_CONFIG_DIR"] == "/home/u/.claude-alt" and env["PATH"] == "/usr/bin", desc


@pytest.mark.parametrize("base, extra, want, desc", [
    ({"CLAUDECODE": "1", "HOME": "/h"}, {}, {"HOME": "/h"}, "CLAUDECODE goes"),
    ({"CLAUDE_CODE_CHILD_SESSION": "1"}, {"A": "b"}, {"A": "b"}, "a child-session marker goes; extra is set"),
    ({"CLAUDE_CONFIG_DIR": "/c"}, {}, {"CLAUDE_CONFIG_DIR": "/c"}, "the person's config directory stays"),
])
def test_clean_env(base, extra, want, desc):
    assert launch.clean_env(base, **extra) == want, desc


def test_run_refusing_exits_with_its_reason():
    """A refusal exits non-zero, so the tab stays open on it (wt_argv closes only on a stop)."""
    with pytest.raises(SystemExit) as e:
        launch.run("no-such-session")
    assert "no session no-such-session" in e.value.code


@pytest.mark.parametrize("mac, cwd, command, want, desc", [
    (False, "/home/u/repo", None,
     ["cmd.exe", "/c", "wt.exe", "-w", "wheelhouse-u", "new-tab", "--title", "⌁ demo", "wsl.exe", "-d", "Ubuntu",
      "-u", "u", "--cd", "/home/u/repo", "--", "/bin/bash", "-li"], "WSL: the login shell, nothing of ours but the directory"),
    (False, "/home/u/a;b", None,
     ["cmd.exe", "/c", "wt.exe", "-w", "wheelhouse-u", "new-tab", "--title", "⌁ demo", "wsl.exe", "-d", "Ubuntu",
      "-u", "u", "--cd", r"/home/u/a\;b", "--", "/bin/bash", "-li"], "a ; in the directory escaped for wt"),
    (False, "/home/u/repo", ["/usr/bin/python3", "-m", "claude_wheelhouse", "shell", "k1"],
     ["cmd.exe", "/c", "wt.exe", "-w", "wheelhouse-u", "new-tab", "--title", "⌁ demo", "wsl.exe", "-d", "Ubuntu",
      "-u", "u", "--cd", "/home/u/repo", "--", "/usr/bin/python3", "-m", "claude_wheelhouse", "shell", "k1"],
     "a command in the shell's place, an id its only text"),
    (True, "/Users/u/my repo", None,
     ["osascript", "-e", launch.ITERM, "/bin/bash -lc 'cd '\"'\"'/Users/u/my repo'\"'\"' && exec /bin/bash -li'", "⌁ demo"],
     "macOS: iTerm, the directory quoted"),
])
def test_shell_argv(mac, cwd, command, want, desc):
    """#257: a quick shell's tab, in the session's window, titled with the shell mark."""
    got = launch.shell_argv(cwd, "⌁ demo", mac=mac, shell="/bin/bash", distro="Ubuntu", user="u", command=command)
    assert got == want, desc


@pytest.mark.parametrize("cwd, command, desc", [
    ("/home/u/a&b", None, "a cmd metacharacter in the directory"),
    ("/home/u/repo", ["/bin/x", "a|b"], "or in the command"),
])
def test_shell_argv_refuses_cmd_metacharacters(cwd, command, desc):
    with pytest.raises(ValueError):
        launch.shell_argv(cwd, "t", mac=False, shell="/bin/bash", distro="Ubuntu", user="u", command=command)


def test_shell_env_drops_the_wheelhouses_and_claudes_variables():
    """#257: a runner that did inherit hands no WHEELHOUSE_* or CLAUDE* variable on."""
    base = {"PATH": "/bin", "WHEELHOUSE_DB": "x", "WHEELHOUSE_SESSION_ID": "s", "WHEELHOUSE_TOKEN": "t",
            "CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": "/c", "HOME": "/h"}
    assert launch.shell_env(base) == {"PATH": "/bin", "CLAUDE_CONFIG_DIR": "/c", "HOME": "/h"}


@pytest.mark.parametrize("start, desc", [
    (lambda: subprocess.run(["cmd.exe", "/c", "echo"]), "subprocess.run, a bare name"),
    (lambda: subprocess.Popen(["/nonexistent/WT.EXE", "new-tab"]), "Popen, a path, any case"),
    (lambda: subprocess.run("/nonexistent/wt.exe new-tab", shell=True), "a shell line's program"),
    (lambda: os.system("/nonexistent/powershell.exe -c x"), "os.system"),
    (lambda: os.posix_spawnp("/nonexistent/cmd.exe", ["cmd.exe"], {}), "os.posix_spawnp"),
])
def test_no_test_starts_windows(no_windows_started, start, desc):
    """#388: a test that starts cmd.exe, wt.exe or PowerShell is refused, and fails at its end
    though the code under test caught the error. The record is taken here, so this one passes."""
    before = len(no_windows_started)
    with pytest.raises(PermissionError, match="test guard"):
        start()
    assert len(no_windows_started) == before + 1, desc
    del no_windows_started[before:]


def test_a_launcher_named_in_an_argument_is_no_start_of_it(no_windows_started):
    """#388: only the program is matched, so prose naming wt.exe (a prompt, a commit message) runs."""
    before = len(no_windows_started)
    done = subprocess.run(["echo", "run cmd.exe /c wt.exe new-tab"], capture_output=True, text=True)
    assert done.stdout == "run cmd.exe /c wt.exe new-tab\n"
    assert len(no_windows_started) == before


def test_a_child_process_finds_only_blocking_launchers():
    """#388: a child process the guard can't see (a daemon, the MCP server) finds cmd.exe and
    wt.exe on PATH as fakes that refuse and exit 1, never the real ones."""
    done = subprocess.run(["sh", "-c", "cmd.exe /c echo; wt.exe new-tab"], capture_output=True, text=True)
    assert done.returncode == 1
    assert done.stderr.count("test guard:") == 2, done.stderr


def test_fake_launchers_are_let_through(fake_launchers, no_windows_started):
    """#388: fake_launchers' own cmd.exe and wt.exe run, first on PATH; a real one still doesn't,
    by path or by a bare name on a PATH, the start's own env, that misses the fakes."""
    subprocess.run(["cmd.exe", "/c", "wt.exe", "new-tab"], check=True)
    assert (fake_launchers / "calls.log").read_text() == "cmd.exe /c wt.exe new-tab\n"
    for start in (lambda: subprocess.run(["/nonexistent/wt.exe"]),
                  lambda: subprocess.run(["wt.exe"], env={"PATH": "/usr/bin:/bin"})):
        with pytest.raises(PermissionError, match="test guard"):
            start()
        no_windows_started.pop()


@pytest.mark.parametrize("cap, tail, desc", [
    (None, "--nice 10;", "no cap: no flag"),
    ("4", "--nice 10 --max-cores 4;", "the cap goes to the tab, whose environment is fresh (#417)"),
])
def test_run_line_carries_the_core_cap(monkeypatch, cap, tail, desc):
    if cap:
        monkeypatch.setenv("WHEELHOUSE_MAX_CORES", cap)
    line = launch.run_line(row(), "/py")
    assert line.startswith(f"/py -m claude_wheelhouse run abc-123 {tail}"), desc


@pytest.mark.parametrize("line, calls, desc", [
    ([], [], "no cap: left"),
    (["--max-cores", "2"], [(100, {6, 7})], "the cap the launcher put on run's line"),
])
def test_run_caps_cores_before_exec(sid, tmp_path, monkeypatch, pinned, line, calls, desc):
    from claude_wheelhouse import cli, features
    seen = []
    monkeypatch.setattr(features.os, "sched_getaffinity", lambda pid: set(range(8)), raising=False)
    monkeypatch.setattr(features, "_threads", lambda: [100])
    monkeypatch.setattr(launch.os, "execvpe", lambda *a: seen.append(list(pinned)))
    monkeypatch.setattr(launch, "transcript_exists", lambda sid: False)
    monkeypatch.setattr(launch.sys, "argv", ["claude-wheelhouse", "run", sid, *line])
    monkeypatch.chdir(tmp_path)
    cli.main()
    assert seen == [calls], desc
