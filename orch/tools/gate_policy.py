"""Pure decision policy for the no-poll and main-budget PreToolUse gates.

Convention: ``cmd_or_path`` is the Bash ``command`` for Bash calls, and the bare
target path (``file_path``/``path``/``pattern``) for Read/Grep/Glob calls; a
bare path is recognised by having no whitespace and starting with ``/``, ``~``
or ``./``.

No I/O of any kind lives here: every function takes facts as values and returns
a complete decision dict.
"""

import fnmatch
import itertools
import datetime
import ast
import bisect
import json
import os
import re
import shlex
import tempfile
import warnings

POLL = "poll"
WAIT_FOR = "wait_for"
EXEMPT = "exempt"
HANDS_ON = "hands_on"

# Tools that exist to keep work off the main context; invoking them must never
# be charged to the main-session budget.
_EXEMPT_TOOLS = frozenset(
    {
        "scout",
        "scout.py",
        "wait-for",
        "usage-audit",
        "usage-audit.py",
        "usage-report.py",
    }
)

# Delivery commands the orchestrate skill keeps in the main session: program ->
# argument prefixes that are free there. An empty prefix matches any arguments.
# Waiting and polling (gh pr checks --watch, gh run watch) are not delivery.
_DELIVERY_COMMANDS = {
    "gh": (
        ("pr", "create"), ("pr", "merge"), ("pr", "view"), ("pr", "edit"), ("pr", "close"),
    ),
    "git": (
        ("worktree", "add"), ("worktree", "remove"), ("worktree", "prune"),
        ("worktree", "list"), ("branch", "-d"), ("branch", "-D"),
        ("push",), ("fetch",), ("pull",),
    ),
}

# Tools that write files by hand: always a hands-on call, the file is the subject.
_EDIT_TOOLS = frozenset({"Edit", "Write", "NotebookEdit"})

# Handoffs and reports are the cheap summaries the whole delegation scheme is
# built on: reading one is never the expensive thing.
_REPORT_GLOBS = ("handoff-*.md", "handoff.md", "*-report*.md", "report-*.md")

_SHELL_KEYWORDS = frozenset(
    {
        "while",
        "until",
        "for",
        "do",
        "done",
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "case",
        "esac",
        "select",
        "repeat",
        "time",
        "nohup",
        "exec",
        "command",
        "builtin",
        "!",
    }
)

# Filters that neither justify an exemption nor destroy one when piped onto an
# inspection command.
_NEUTRAL_TOOLS = frozenset({"head", "tail", "wc", "tr", "sort", "uniq", "cut", "jq"})

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SEPARATORS = (";", "&", "|", "\n", "{", "}", "(", ")")

_STAT_FLAGS = ("--stat", "--numstat", "--shortstat", "--name-status", "--name-only")

# A plugin agent carries its plugin's name as a prefix (`orch:builder`); rights
# and budgets are keyed by the bare type.
_AGENT_TYPE_PREFIX = re.compile(r"^[A-Za-z0-9_-]+:")


def agent_type_name(raw):
    """The agent type without one leading ``<plugin>:`` prefix."""
    return _AGENT_TYPE_PREFIX.sub("", (raw or "").strip(), count=1)


# The orch plugin's agent types, read from its agents/ directory next to this
# file; the model spawns them only as `orch:<type>`, so every text it reads
# names them that way. Built-in types (`claude-code-guide`) stay bare.
_ORCH_AGENTS_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "agents")
ORCH_AGENTS = frozenset(n[:-3] for n in os.listdir(_ORCH_AGENTS_DIR) if n.endswith(".md"))


def agent_ref(type_name):
    """The name the model spawns ``type_name`` by: ``orch:<type>`` for an orch type."""
    return "orch:" + type_name if type_name in ORCH_AGENTS else type_name


_PLAIN_WORD = re.compile(r"^[^\s;&|()<>`\\'\"]*$")


def _strip_quotes(cmd, keep_words=False):
    """Blank out single/double-quoted spans so their contents cannot be read as
    shell structure (``grep -r "sleep" .`` must not look like a sleep call).
    With ``keep_words``, a span that is one plain word (`"$PID"`, `'s2_chain'`)
    keeps its text, since it cannot change the structure."""
    out = []
    quote = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote is None:
            if ch == "\\":
                out.append(" ")
                i += 2
                continue
            if ch in ("'", '"'):
                quote, opened = ch, i + 1
                out.append(" ")
                i += 1
                continue
            out.append(ch)
            i += 1
            continue
        if ch == "\\" and quote == '"':
            i += 2
            continue
        if ch == quote:
            quote = None
            if keep_words and _PLAIN_WORD.match(cmd[opened:i]):
                out[-1] = cmd[opened:i]
        i += 1
    return "".join(out)


def _segments(cmd):
    """Split a quote-stripped command into shell segments on separators."""
    parts = []
    buf = []
    for ch in cmd:
        if ch in _SEPARATORS:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return [p for p in (s.strip() for s in parts) if p]


def _tokens_after_keywords(segment):
    """Tokens of one segment with leading keywords/env-assignments removed, so
    that ``tokens[0]`` is the command actually being invoked."""
    tokens = segment.split()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in _SHELL_KEYWORDS:
            if low == "repeat" and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                i += 1
            i += 1
            continue
        if _ENV_ASSIGN.match(tok):
            i += 1
            continue
        break
    return _unwrap(tokens[i:])


# Wrappers that stand in front of the command that actually matters
# (`rtk git status`, `python3 usage-audit.py`, `poetry run pytest ...`).
_WRAPPERS = {
    "rtk": ("proxy",),
    "poetry": ("run",),
    "uv": ("run", "tool"),
    "env": (),
    "node": (),
    "bash": (),
    "sh": (),
    "zsh": (),
}
_PYTHON = re.compile(r"^python[0-9.]*$")


def _unwrap(tokens):
    """Drop interpreter/wrapper prefixes so the wrapped program is classified."""
    for _ in range(4):
        if not tokens:
            return tokens
        prog = os.path.basename(tokens[0].rstrip("/"))
        if prog in _WRAPPERS:
            tokens = tokens[1:]
            while tokens and tokens[0] in _WRAPPERS.get(prog, ()):
                tokens = tokens[1:]
        elif _PYTHON.match(prog):
            tokens = tokens[1:]
        else:
            return tokens
        while tokens and tokens[0].startswith("-"):
            tokens = tokens[1:]
    return tokens


def _program(tokens):
    if not tokens:
        return ""
    return os.path.basename(tokens[0].rstrip("/"))


def _is_bare_path(text):
    return bool(text) and not any(c.isspace() for c in text) and (
        text.startswith("/") or text.startswith("~") or text.startswith("./")
    )


def _is_report_path(text):
    base = os.path.basename(text.rstrip("/"))
    return any(fnmatch.fnmatch(base, pat) for pat in _REPORT_GLOBS)


# git global options that take a separate value (`git -C <dir> push`).
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})


def _subcommand_args(prog, args):
    """Arguments from the subcommand on, past git's global options."""
    if prog != "git":
        return args
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _GIT_VALUE_OPTIONS else 1
    return args[i:]


def _segment_class(tokens):
    prog = _program(tokens)
    args = tokens[1:]
    if prog in _EXEMPT_TOOLS:
        return EXEMPT
    sub = _subcommand_args(prog, args)
    if any(tuple(sub[: len(pre)]) == pre for pre in _DELIVERY_COMMANDS.get(prog, ())):
        return EXEMPT
    if prog == "git":
        sub = args[0] if args else ""
        if sub == "status":
            return EXEMPT
        if sub == "log" and "--oneline" in args:
            return EXEMPT
        if sub in ("diff", "show") and any(f in args for f in _STAT_FLAGS):
            return EXEMPT
        return HANDS_ON
    if prog == "gh":
        if args[:2] == ["pr", "checks"] and "--watch" not in args:
            return EXEMPT
        if args[:2] == ["run", "view"]:
            return EXEMPT
        return HANDS_ON
    if prog in _NEUTRAL_TOOLS:
        return "neutral"
    return HANDS_ON


def _is_pacing_sleep(tokens, min_seconds):
    """A ``sleep`` whose every argument is a number of seconds below the
    polling threshold paces requests; it is work, not a wait."""
    args = tokens[1:]
    if not args:
        return False
    total = 0.0
    for arg in args:
        try:
            total += float(arg)
        except ValueError:
            return False
    return total < min_seconds


def classify_command(cmd_or_path, params=None):
    """Return one of ``poll``/``wait_for``/``exempt``/``hands_on``.

    A ``sleep`` shorter than ``poll_sleep_min_seconds`` (from ``params``) is
    pacing between requests and does not make the command a poll."""
    if not cmd_or_path or not cmd_or_path.strip():
        return HANDS_ON

    text = cmd_or_path.strip()
    if _is_bare_path(text) and _is_report_path(text):
        return EXEMPT

    stripped = _strip_quotes(text)
    segment_tokens = [_tokens_after_keywords(seg) for seg in _segments(stripped)]
    programs = [_program(t) for t in segment_tokens]

    if any(p == "wait-for" for p in programs):
        return WAIT_FOR
    min_sleep = float(_merged_params(params)["poll_sleep_min_seconds"])
    if any(
        p == "sleep" and not _is_pacing_sleep(t, min_sleep)
        for p, t in zip(programs, segment_tokens)
    ):
        return POLL

    classes = [_segment_class(t) for t in segment_tokens if t]
    if classes and EXEMPT in classes and HANDS_ON not in classes:
        return EXEMPT
    return HANDS_ON


_SUBAGENT_PROTOCOL = (
    "A Bash call without a timeout is moved to the background by the harness after the "
    "default 2 minutes (120000 ms), and a command the harness moves to the background "
    "is the trap: every Bash call that can run past 2 minutes sets timeout 600000 and "
    "finishes under it. "
    "A subagent runs every command in the foreground with Bash timeout 600000. Work "
    "longer than one call is a script that keeps its checkpoint on disk (cursor, "
    "counter, partial output) and runs in slices of at most ~570 s, one slice per Bash "
    "call, all calls in the same turn, the last slice reporting. External state is "
    "awaited with `~/.claude/tools/wait-for --every 30 --max 570 -- <condition>` in "
    "the foreground, repeated in the same turn; a subagent never ends its turn to wait."
)

_POLL_REASON = (
    "Polling loops are refused: a `sleep` of the polling threshold or longer, alone or "
    "in a `while`/`until` loop, burns a model turn per tick and blocks the call. A short "
    "`sleep` pacing requests is allowed. A loop inside ONE Bash call does not itself "
    "cost a model turn per iteration; repeated tool round trips do. " + _SUBAGENT_PROTOCOL + " The main session "
    "waits on external state with a Monitor whose command prints nothing until the "
    "state is terminal, or an `orch:watcher` agent, or background wait-for only for a few "
    "minutes (the harness kills background Bash tasks with exit 144 at its own events, "
    "and a killed task reports nothing). A wait until a clock time, or longer than one "
    "Monitor (a deploy window hours away), is one `CronCreate` one-shot at that time, "
    "named in the reply with its id. Escape hatch: a line "
    "`NO_POLL_OVERRIDE: <reason>` in the command (a reason is required); it overrides the polling heuristic "
    "only, and every use is logged."
)

_SUBAGENT_BACKGROUND_REASON = (
    "run_in_background is refused for subagents: the harness kills background Bash "
    "tasks with exit 144 at its own events, and a subagent that ends its turn to wait "
    "for the notification is never resumed. " + _SUBAGENT_PROTOCOL + " Escape hatch: "
    "a line `NO_POLL_OVERRIDE: <reason>` in the command (a reason is required); it is logged, "
    "and you must then block in the same turn on a foreground `wait-for` (timeout "
    "600000, `--max 570`, repeated on exit 124) until that task has finished."
)

_BASH_TIMEOUT_DEFAULT_MS = 120000  # the harness default when a call sets none
_WAIT_FOR_DEFAULT_MAX = 1800.0  # tools/wait-for parse_args default
_WAIT_FOR_REASON = (
    "This foreground wait-for would outlive its Bash call: the harness moves a call "
    "that reaches its timeout (default 120000 ms) to the background, which is the "
    "trap a subagent never recovers from. Fix: pass `--max {max_s}` to wait-for and "
    "set `timeout: {timeout_ms}` on the Bash call; on exit 124 repeat the same call in "
    "the same turn. (Seen: --max {seen_max:g}, timeout {seen_timeout} ms.)"
)


def _wait_for_max(cmd):
    """The ``--max`` seconds of the first wait-for invocation in ``cmd``, the
    tool's default when absent, or None when the value is not a number."""
    for segment in _segments(_strip_quotes(cmd)):
        tokens = _tokens_after_keywords(segment)
        if _program(tokens) != "wait-for":
            continue
        args = tokens[1:]
        for i, arg in enumerate(args):
            if arg == "--":
                break
            value = None
            if arg == "--max" and i + 1 < len(args):
                value = args[i + 1]
            elif arg.startswith("--max="):
                value = arg.split("=", 1)[1]
            if value is not None:
                try:
                    return float(value)
                except ValueError:
                    return None
        return _WAIT_FOR_DEFAULT_MAX
    return _WAIT_FOR_DEFAULT_MAX


def poll_decision(cmd, run_in_background, agent_type="", params=None, timeout_ms=None):
    """Subagents: refuse any background command, and a foreground wait-for
    whose --max would outlive its Bash timeout. Everyone: refuse a foreground
    polling construct. Main session background calls pass.

    ``timeout_ms`` is the Bash call's timeout; None means the harness default.
    A refusal becomes {"decision": "override", "reason": ...} when the command
    carries a NO_POLL_OVERRIDE marker (override_marker)."""
    decision = _poll_rule(cmd, run_in_background, agent_type, params, timeout_ms)
    reason = override_marker(cmd, "NO_POLL_OVERRIDE", params)
    if decision["decision"] == "deny" and reason:
        return {"decision": "override", "reason": reason}
    return decision


# An experiment left running past the call: a script or binary of the session
# whose result is read and judged later. It is only worth starting if its
# outcomes lead to different steps (CASE-58: a fine-tune relaunched after it
# had already failed the gate). Servers, tunnels and watchers are
# infrastructure, not runs.
_DETACH_HEADS = frozenset({"nohup", "setsid", "disown"})
# Programs that run the command given after their options, with the options
# that take a separate value (`timeout` also takes its duration). `rtk`,
# `poetry` and `uv` count only before their subcommand from _WRAPPERS.
_LAUNCH_WRAPPERS = {
    "nohup": (), "setsid": (), "disown": (), "caffeinate": ("-t", "-w"),
    "timeout": ("-s", "--signal", "-k", "--kill-after"), "nice": ("-n", "--adjustment"),
    "ionice": ("-c", "-n", "-p"), "sudo": ("-u", "-g", "-C", "-D", "-h", "-p", "-U", "-r", "-t"),
    "stdbuf": ("-i", "-o", "-e"), "env": ("-u", "-C", "--unset", "--chdir"), "time": ("-f", "-o"),
    "exec": ("-a",), "command": (), "builtin": (), "rtk": (),
    "poetry": ("-C", "--directory", "-P", "--project"),
    "uv": ("-p", "--python", "--with", "--with-requirements", "--with-editable", "--project",
           "--directory", "--group", "--extra", "--env-file", "--index", "--package", "--from"),
}
_INTERPRETER_VALUE_OPTIONS = frozenset(
    {"-W", "-X", "-o", "-O", "+o", "+O", "-r", "--require", "--import", "--loader"})
_INLINE_CODE_OPTIONS = frozenset({"-m", "-c", "-e", "--eval"})
_JOB_ENDERS = frozenset({"kill", "pkill", "killall", "wait"})
_WAIT_PROGRAMS = frozenset(
    {"sleep", "wait-for", "tail", "grep", "test", "[", "[[", "true", "false", ":",
     "break", "echo", "pgrep", "date"}
)
_SCRIPT_INTERPRETERS = re.compile(r"^(python[0-9.]*|bash|sh|zsh|node)$")
_SCRIPT_SUFFIX = re.compile(r"\.(py|sh|js|mjs|ts)$")
_SERVICE_PROGRAMS = frozenset(
    {"vite", "next", "npm", "npx", "pnpm", "yarn", "kubectl", "ssh", "docker", "docker-compose",
     "tail", "caddy", "nginx", "uvicorn", "gunicorn", "serve"}
)
_NOT_SCRIPTS = frozenset({"wait-for", "check-run"})
_SYSTEM_DIRS = ("/usr/", "/bin/", "/sbin/", "/opt/homebrew/")
_OUTCOMES_RE = re.compile(r"^#\s*OUTCOMES:(.*)$")
# `2>&1`, `&>f`, `<&3`: an ampersand inside a redirection is not a separator.
_REDIRECT_AMP = re.compile(r"(?<=[<>])&|&(?=>)")
_REDIRECTION = re.compile(r"^\d*(>>|>\||>|<<<|<<|<)(.*)$")
_COMMAND_OPS = ("&&", "||", "|&", ";;", "&", "|", ";", "\n", "(", ")")
_OPENERS = frozenset({"while", "until", "for", "select", "if", "{"})
_CLOSERS = frozenset({"done", "fi", "}"})
_JOB_REF = re.compile(r"^\$(!|\{!\})$")
_OUTCOMES_LINE = "# OUTCOMES: <outcome> -> <step>; <outcome> -> <step>"


def _shell_tokens(script):
    """(text, position, is_operator) of a quote-stripped script; `$(...)`,
    `${...}`, `<(...)` and `>(...)` stay inside their word."""
    out, i, n = [], 0, len(script)
    while i < n:
        if script[i] in " \t":
            i += 1
            continue
        op = next((o for o in _COMMAND_OPS if script.startswith(o, i)), None)
        if op:
            out.append((op, i, True))
            i += len(op)
            continue
        start, depth = i, 0
        while i < n:
            if script[i] in "$<>" and script[i + 1:i + 2] in ("(", "{"):
                depth, i = depth + 1, i + 2
            elif depth and script[i] in "({":
                depth, i = depth + 1, i + 1
            elif depth and script[i] in ")}":
                depth, i = depth - 1, i + 1
            elif not depth and script[i] in " \t\n;&|()":
                break
            else:
                i += 1
        out.append((script[start:i], start, False))
    return out


def _commands(script):
    """Simple commands of a script: words, end position, ``bg`` (position of
    the `&` that backgrounds the statement holding it, else None) and ``cond``
    (the condition of a while/until loop). A compound command (loop, if,
    subshell, brace group) belongs whole to the statement it stands in."""
    commands, frames, words, cond = [], [([], [])], [], [False]

    def close(position):
        if words:
            frames[-1][0].append(len(commands))
            frames[-1][1].append(len(commands))
            commands.append({"words": words[:], "end": position, "bg": None, "cond": cond[0]})
            del words[:]
        cond[0] = False

    def pop():
        if len(frames) > 1:
            members = frames.pop()[1]
            frames[-1][0].extend(members)
            frames[-1][1].extend(members)

    for text, pos, is_op in _shell_tokens(script):
        if not is_op:
            if words or text not in _OPENERS | _CLOSERS | {"do", "then", "else", "elif", "!"}:
                words.append(text)
            elif text in _CLOSERS:
                pop()
            elif text in _OPENERS:
                frames.append(([], []))
                cond[0] = text in ("while", "until")
            continue
        close(pos)
        if text == "(":
            frames.append(([], []))
        elif text == ")":
            pop()
        elif text in (";", "\n", ";;", "&"):
            if text == "&":
                for idx in frames[-1][0]:
                    if commands[idx]["bg"] is None:
                        commands[idx]["bg"] = pos
            del frames[-1][0][:]
    close(len(script))
    return commands


def _launch_head(words):
    """(tokens from the launched program on, detached): env assignments,
    redirections, shell keywords and wrappers that run the command after them
    (nohup, setsid, caffeinate, timeout, sudo, `rtk proxy`, `uv run` ...) removed."""
    tokens, detached, i = list(words), False, 0
    while i < len(tokens):
        tok = tokens[i]
        prog = os.path.basename(tok)
        redirection = _REDIRECTION.match(tok)
        if redirection:
            i += 1 if redirection.group(2) else 2
            continue
        if _WRAPPERS.get(prog) and tokens[i + 1:i + 2] and tokens[i + 1] in _WRAPPERS[prog]:
            i += 2
        elif prog in _LAUNCH_WRAPPERS and not _WRAPPERS.get(prog):
            detached = detached or prog in _DETACH_HEADS
            i += 1
        elif _ENV_ASSIGN.match(tok) or tok.lower() in _SHELL_KEYWORDS:
            i += 1
            continue
        else:
            break
        values = _LAUNCH_WRAPPERS.get(prog, ())
        while i < len(tokens) and (tokens[i].startswith("-") or _ENV_ASSIGN.match(tokens[i])):
            i += 2 if tokens[i] in values else 1
        if prog == "timeout":
            i += 1
    head = tokens[i:]
    return head, detached or _program(head) in ("tmux", "screen")


def _is_script_path(token):
    return ("/" in token or bool(_SCRIPT_SUFFIX.search(token))) and not token.startswith(_SYSTEM_DIRS)


def _runs_script(tokens):
    """True when the launched command runs a script or binary of the session:
    an interpreter given a file path, or a path to the file itself."""
    prog = _program(tokens)
    if not tokens or prog in _SERVICE_PROGRAMS or prog in _NOT_SCRIPTS or "node_modules/" in tokens[0]:
        return False
    if prog in ("tmux", "screen"):
        return any(_runs_script(_launch_head(tokens[i:])[0])
                   for i in range(1, len(tokens)) if not tokens[i].startswith("-"))
    if not _SCRIPT_INTERPRETERS.match(prog):
        return _is_script_path(tokens[0])
    i = 1
    while i < len(tokens) and tokens[i].startswith(("-", "+")):
        if tokens[i] in _INLINE_CODE_OPTIONS:
            return False
        i += 2 if tokens[i] in _INTERPRETER_VALUE_OPTIONS else 1
    return i < len(tokens) and not _REDIRECTION.match(tokens[i]) and _is_script_path(tokens[i])


def _is_pure_wait(commands):
    """Only waiting: wait programs, at least one of them a sleep, wait-for or
    `tail -f`; a loop condition may be a script of the session (`until ./check.sh`)."""
    programs = []
    for command in commands:
        head = _launch_head(command["words"])[0]
        if not head or (command["cond"] and _runs_script(head)):
            continue
        prog = _program(head)
        if prog not in _WAIT_PROGRAMS:
            return False
        if prog == "tail" and not any(t in ("-f", "-F") for t in head[1:]):
            prog = "tail-static"
        programs.append(prog)
    return any(p in ("sleep", "wait-for", "tail") for p in programs)


def _detached_launches(commands):
    """[(launch position, command indices)] of the script or binary runs the
    call leaves going: a statement backgrounded with `&` (every command of its
    pipeline, subshell, brace group or loop), or one under nohup/setsid/tmux."""
    statements = {}
    for idx, command in enumerate(commands):
        if command["bg"] is not None:
            statements.setdefault(command["bg"], []).append(idx)
        elif _launch_head(command["words"])[1]:
            statements.setdefault(command["end"], []).append(idx)
    return [
        (pos, idxs) for pos, idxs in sorted(statements.items())
        if not _is_pure_wait([commands[i] for i in idxs])
        and any(_runs_script(_launch_head(commands[i]["words"])[0]) for i in idxs)
    ]


def _ends_launch(commands, pos, idxs):
    """True when a foreground kill, pkill, killall or wait after the launch at
    ``pos`` targets that job: `$!` or a variable assigned from it while it is
    the latest background job, a job spec, a bare wait, or a pkill pattern
    found in the launched command."""
    jobs = sorted({c["bg"] for c in commands if c["bg"] is not None})

    def latest_job(at):
        return max((j for j in jobs if j < at), default=None)

    names = {}
    text = " ".join(" ".join(commands[i]["words"]) for i in idxs)
    for command in commands:
        for word in command["words"][:1]:
            name, eq, value = word.partition("=")
            if eq and _JOB_REF.match(value):
                names[name] = latest_job(command["end"])
        head = _launch_head(command["words"])[0]
        prog = _program(head)
        if command["bg"] is not None or command["end"] <= pos or prog not in _JOB_ENDERS:
            continue
        options = [a for a in head[1:] if a.startswith("-")]
        args = [a for a in head[1:] if not a.startswith("-")]
        if prog == "wait" and not args:
            return True
        if prog in ("pkill", "killall"):
            if args and _pattern_in(args[-1], text):
                return True
            continue
        if prog == "kill" and ("-0" in options or "0" in args[:1]):
            continue
        for arg in args:
            ref = arg.lstrip("$").strip("{}")
            if arg.startswith("%") or "jobs" in arg:
                return True
            if (_JOB_REF.match(arg) and latest_job(command["end"]) == pos) or (
                    arg.startswith("$") and names.get(ref) == pos):
                return True
    return False


def _pattern_in(pattern, text):
    try:
        return re.search(pattern, text) is not None
    except re.error:
        return pattern in text


def _outcome_steps(command):
    """Steps of the `# OUTCOMES: o -> s; o -> s` line; pairs missing a side do not count."""
    for line in (command or "").splitlines():
        match = _OUTCOMES_RE.match(line.strip())
        if not match:
            continue
        steps = []
        for pair in match.group(1).split(";"):
            outcome, arrow, step = pair.partition("->")
            if arrow and outcome.strip() and step.strip():
                steps.append(" ".join(step.lower().split()))
        return steps
    return []


def _outcomes_commands(command):
    script, _ = _split_heredocs(command or "")
    script = "\n".join(l for l in script.split("\n") if not l.lstrip().startswith("#"))
    return _commands(_REDIRECT_AMP.sub(" ", _strip_quotes(script, keep_words=True)))


def is_pure_wait(command):
    """True when the whole command only waits (wait-for, a bare sleep, tail -f,
    or a sleep loop whose condition runs a script of the session): its own exit
    is the event a caller waits for."""
    return _is_pure_wait(_outcomes_commands(command))


def outcomes_decision(command, run_in_background, params=None):
    """A script or binary of the session left running past the call (detached,
    or the whole call in the background) must name, in a `# OUTCOMES:` line, at
    least ``outcomes_min_pairs`` outcomes leading to at least two different
    steps. Exempt: a background call that is only a wait, and a launch that a
    later kill or wait of the same call stops or awaits. No override marker
    exempts."""
    commands = _outcomes_commands(command)
    launches = _detached_launches(commands)
    open_launches = [(pos, idxs) for pos, idxs in launches if not _ends_launch(commands, pos, idxs)]
    ended = {i for _, idxs in launches for i in idxs} - {i for _, idxs in open_launches for i in idxs}
    runs = [" ".join(_launch_head(c["words"])[0]) for i, c in enumerate(commands)
            if (open_launches and i in open_launches[0][1]) or (not open_launches and i not in ended)
            if _runs_script(_launch_head(c["words"])[0])]
    if open_launches:
        trigger = "detach"
    elif run_in_background and runs and not _is_pure_wait(commands):
        trigger = "background"
    else:
        return {"decision": "allow", "reason": "", "trigger": "", "launch": ""}
    steps = _outcome_steps(command)
    if len(steps) < int(_merged_params(params)["outcomes_min_pairs"]):
        reason = (
            "This command starts a script or binary of the session whose result arrives after "
            "the call ({}: `{}`). Name each outcome of the run and the step it leads to in a "
            "line `{}` (at least two outcomes). A run whose every outcome leads to the same "
            "step is not run: report the fact already in hand instead.".format(
                trigger, runs[0], _OUTCOMES_LINE)
        )
    elif len(set(steps)) < 2:
        reason = (
            "Every outcome in the `# OUTCOMES:` line leads to the same step ({}). A run whose "
            "every outcome leads to the same step is not run: take that step now, or report the "
            "fact already in hand instead.".format(steps[0])
        )
    else:
        return {"decision": "allow", "reason": "", "trigger": trigger, "launch": runs[0]}
    return {"decision": "deny", "reason": reason, "trigger": trigger, "launch": runs[0]}


def _poll_rule(cmd, run_in_background, agent_type, params, timeout_ms):
    if run_in_background:
        if agent_type:
            return {"decision": "deny", "reason": _SUBAGENT_BACKGROUND_REASON}
        return {"decision": "allow"}
    kind = classify_command(cmd, params)
    if kind == POLL:
        return {"decision": "deny", "reason": _POLL_REASON}
    if kind == WAIT_FOR and agent_type:
        merged = _merged_params(params)
        max_allowed = float(merged["wait_for_max_seconds"])
        timeout_cap = int(merged["bash_timeout_max_ms"])
        timeout = _BASH_TIMEOUT_DEFAULT_MS if timeout_ms is None else float(timeout_ms)
        max_s = _wait_for_max(cmd)
        if max_s is None or max_s > max_allowed or timeout < (max_s + 30) * 1000:
            return {
                "decision": "deny",
                "reason": _WAIT_FOR_REASON.format(
                    max_s=int(max_allowed),
                    timeout_ms=timeout_cap,
                    seen_max=max_s if max_s is not None else float("nan"),
                    seen_timeout=int(timeout),
                ),
            }
    return {"decision": "allow"}


# Phrases of a final reply that ends a turn in order to wait. Matched
# case-insensitively, as whole words, against the agent's last assistant text.
WAITING_PHRASES = (
    r"i(?:'|\u2019)?ll wait",
    r"i will wait",
    r"wait(?:ing)? for the background",
    r"end (?:this|my) turn now",
    r"will resume when",
    r"waiting for the (?:task )?notification",
    r"wait for the (?:task )?notification",
)
_WAITING_RE = re.compile(r"(?<![\w'\u2019])(?:" + "|".join(WAITING_PHRASES) + r")(?!\w)", re.IGNORECASE)
# "still running" is a wait only about the agent's own run: a possessive of the
# agent before it in its clause ("my backfill is still running") and no negation
# there ("none of mine is still running"); "the tests are still running", "I see
# the CI run is still running" or a leftover port-forward is another object.
_STILL_RUNNING_RE = re.compile(r"(?<![\w-])still running(?!\w)", re.IGNORECASE)
_PARENTHESIS_RE = re.compile(r"\([^()]*\)")
_OWN_RUN_RE = re.compile(r"(?<![\w'\u2019])(?:my|mine|мо[йяёеи])(?![\w'\u2019])", re.IGNORECASE)
_CLAUSE_NEGATION_RE = re.compile(
    r"(?<![\w'\u2019])(?:no|none|nothing|not|never)(?![\w'\u2019])|n['\u2019]t(?!\w)", re.IGNORECASE)

# Fixed sentence of the block reason; the hook finds it in the transcript to
# know the agent was already returned once.
SLEEPING_STOP_MARKER = "Nothing resumes a subagent that ends its turn to wait."

_SLEEPING_STOP_REASON = (
    SLEEPING_STOP_MARKER + " Do not end the turn to wait. " + _SUBAGENT_PROTOCOL + " {tasks}"
    "Then give your COMPLETE final reply again: only your last message reaches the "
    "caller."
)


# Only the end of the final reply decides: a report that mentions a waiting
# phrase early (or quotes one) is not a reply that stops to wait.
WAITING_TAIL_CHARS = 600
_QUOTE_PAIRS = {'"': '"', "`": "`", "'": "'", "\u201c": "\u201d", "\u2018": "\u2019",
    "\u00ab": "\u00bb", "\u201e": "\u201c",
}


def _blank_quoted(text):
    """Replace the contents of closed "...", `...`, '...', curly, «...» and „...“ spans
    with spaces, keeping the length. A single quote between two word characters
    is an apostrophe (I'll, don't), not a quote; an unclosed quote is literal."""
    chars = list(text)
    n = len(chars)
    i = 0
    while i < n:
        opener = chars[i]
        closer = _QUOTE_PAIRS.get(opener)
        if closer is None or (
            opener in ("'", "\u2018") and i > 0 and chars[i - 1].isalnum()
        ):
            i += 1
            continue
        j = i + 1
        while j < n:
            if chars[j] == closer and not (
                closer in ("'", "\u2019")
                and j + 1 < n
                and chars[j + 1].isalnum()
                and chars[j - 1].isalnum()
            ):
                break
            j += 1
        if j >= n:
            i += 1
            continue
        for k in range(i, j + 1):
            chars[k] = " "
        i = j + 1
    return "".join(chars)


def is_waiting_text(text):
    """True when the end of the final reply, outside quoted spans, says the
    agent is waiting: a waiting phrase, or "still running" about its own run."""
    tail = _blank_quoted(text or "")[-WAITING_TAIL_CHARS:]
    if _WAITING_RE.search(tail):
        return True
    for match in _STILL_RUNNING_RE.finditer(tail):
        before = _PARENTHESIS_RE.sub(" ", tail[:match.start()])  # "my download (task b1) is still running"
        clause = before[_clause_bounds(before, len(before))[0]:]
        if _OWN_RUN_RE.search(clause) and not _CLAUSE_NEGATION_RE.search(clause):
            return True
    return False


def sleeping_stop_decision(
    last_assistant_text, unresolved_background_ids, stop_hook_active, prior_block_seen
):
    """Return a subagent once when its final reply waits, or when a background
    task it launched is still unaccounted for; let the second stop through.

    Only this hook's own marker proves the agent was already returned:
    ``stop_hook_active`` is set by any SubagentStop hook's block (e.g. the
    checks gate), so it is accepted for logging but never allows the stop."""
    if prior_block_seen:
        return {"decision": "allow"}
    ids = sorted(unresolved_background_ids or ())
    if not ids and not is_waiting_text(last_assistant_text):
        return {"decision": "allow"}
    tasks = (
        "Background task(s) {} are unaccounted for: stop them (TaskStop) or wait for "
        "them with foreground wait-for and read their output. ".format(", ".join(ids))
        if ids
        else ""
    )
    return {"decision": "block", "reason": _SLEEPING_STOP_REASON.format(tasks=tasks)}


_BUDGET_REMIND = (
    "Budget: {calls} hands-on calls in this window at {ctx}k context. Hand the reads "
    "still ahead to one orch:scout or orch:prod-probe when you expect them to return "
    "more than about {tokens:,} tokens of results (about {kb} KB of output); otherwise "
    "read them here in one batched message."
)


def tool_call_class(tool_name, cmd_or_path, params=None):
    """Budget class of one main-session tool call: a hand edit is always
    hands-on; every other tool is classified by its command or path."""
    if tool_name in _EDIT_TOOLS:
        return HANDS_ON
    return classify_command(cmd_or_path, params)


_WAIT_SHOWS_LINE = re.compile(r"^[ \t]*#?[ \t]*WAIT_SHOWS:[ \t]*(.*)$", re.MULTILINE)
_WAIT_SHOWS_NULL = {"nothing", "none", "-", "n/a"}
_WAIT_SHOWS_WHERE = {
    "CronCreate": "to the CronCreate prompt",
    "Monitor": "as a `# WAIT_SHOWS:` line in the Monitor command or description",
    "Bash": "as a `# WAIT_SHOWS:` line in the Bash command",
}
_WAIT_SHOWS_MISSING = (
    'Refused by wait-shows-gate: this wait is armed {hours:.1f} h ahead as a check. Behaviour is proven by a pure function on real input; a wait for an event is the rare exception, proven at the call: add a line `WAIT_SHOWS: <the fact only this event produces; why one pure function on stored data cannot answer it; why the refactor that would make it answerable is impossible or beyond the budget>`'
    " {where}. "
    "If a pure function can answer it, do not arm the wait: run it on today's rows now, read-only, and report that as the check; the event may still be observed in the background. (Retro 2026-11-05: a 16 h one-shot on the next digest send was armed while the digest was a function of stored rows and took 3 minutes to compute.)"
)
_WAIT_SHOWS_NOTHING = (
    "Refused by wait-shows-gate: WAIT_SHOWS is nothing, so a pure function on stored data answers it: do not arm the wait; run that function on today's rows now, read-only, and report the result as the check. Arm a background observation only with a fact it produces that no pure function can (a delivery path, a first run of new wiring), with the refactor cost that rules out making it pure."
)


def _cron_horizon_minutes(cron, now):
    """Minutes from ``now`` to the next fire of a one-shot ``m h dom mon dow``
    cron in local time; ``*`` in dom or mon is today's value; a time not after
    ``now`` rolls to the next day. None when the string is not of that form."""
    fields = (cron or "").split()
    if len(fields) != 5:
        return None
    try:
        minute, hour = int(fields[0]), int(fields[1])
        day = now.day if fields[2] == "*" else int(fields[2])
        month = now.month if fields[3] == "*" else int(fields[3])
        fire = now.replace(month=month, day=day, hour=hour, minute=minute,
                           second=0, microsecond=0)
    except ValueError:
        return None
    if fire <= now:
        fire += datetime.timedelta(days=1)
    return (fire - now).total_seconds() / 60.0


def wait_shows_decision(tool_name, tool_input, now, params=None):
    """A deferred wait armed ``wait_shows_min_minutes`` or more ahead (a
    one-shot CronCreate, a Monitor timeout, a pure Bash wait-for) must carry a
    ``WAIT_SHOWS:`` line with the exception's proof (the fact only that event
    produces, why no pure function on stored data answers it, why the refactor
    is impossible or over budget); a null answer is refused too. Unparseable horizons are allowed (fail open)."""
    tool_input = tool_input or {}
    if tool_name == "CronCreate":
        if tool_input.get("recurring"):
            return {"decision": "allow"}
        minutes = _cron_horizon_minutes(tool_input.get("cron"), now)
        text = tool_input.get("prompt") or ""
    elif tool_name == "Monitor":
        try:
            minutes = float(tool_input.get("timeout_ms")) / 60000.0
        except (TypeError, ValueError):
            minutes = None
        text = (tool_input.get("command") or "") + "\n" + (tool_input.get("description") or "")
    elif tool_name == "Bash":
        text = tool_input.get("command") or ""
        seconds = _wait_for_max(text) if is_pure_wait(text) else None
        minutes = None if seconds is None else seconds / 60.0
    else:
        return {"decision": "allow"}
    if minutes is None or minutes < float(_merged_params(params)["wait_shows_min_minutes"]):
        return {"decision": "allow"}
    match = _WAIT_SHOWS_LINE.search(text)
    if not match or not match.group(1).strip():
        return {"decision": "deny", "reason": _WAIT_SHOWS_MISSING.format(
            hours=minutes / 60.0, where=_WAIT_SHOWS_WHERE[tool_name])}
    if match.group(1).strip().lower() in _WAIT_SHOWS_NULL:
        return {"decision": "deny", "reason": _WAIT_SHOWS_NOTHING}
    return {"decision": "allow"}


SUBAGENT_DIALOG_DENY = (
    "Not run: nobody answers a subagent's permission dialog. It comes from a check Claude Code "
    "applies in every mode; for a shell command, usually it cannot be sure it reads the command "
    "as the shell will, so cannot rule out a removal. A shell command deleting nothing may be "
    "resent simpler: plain syntax bash and zsh both read, one step per command, file edits with "
    "the edit tool. A deleting part is not resent: judge whether the rest makes sense without "
    "it; report that part to your caller with the exact command. If the simpler form is refused "
    "too, the call is no shell command, or an owner's rule raised the dialog, report the call to "
    "your caller and try no other form."
)


def subagent_dialog_decision(agent_id, permission_mode):
    """A permission dialog raised by a subagent's call (``agent_id`` set) in a
    bypassPermissions session is denied with ``SUBAGENT_DIALOG_DENY``: nobody
    answers it (the dialogs observed in that mode came from built-in checks no
    mode approves). Every other dialog is left to its built-in behaviour (``none``)."""
    if agent_id and permission_mode == "bypassPermissions":
        return {"decision": "deny", "message": SUBAGENT_DIALOG_DENY}
    return {"decision": "none"}


def override_marker(text, name, params=None):
    """Return the reason of an override marker ``name`` in ``text``, else None.

    A marker is a line that, after whitespace and an optional leading ``#``,
    is ``NAME: <reason>`` (the rest of the line) or ``NAME="<reason>"`` (the
    quoted part; the ``=`` form requires quotes). The reason, stripped of
    whitespace and quotes, must be at least ``override_reason_min_chars``
    long. A marker elsewhere in a line (a grep argument, a string) is not an
    override."""
    min_chars = int(_merged_params(params)["override_reason_min_chars"])
    pattern = re.compile(
        r"^#?\s*" + re.escape(name) + r"\s*(?::(.*)|=\s*(\"[^\"]*\"|'[^']*'))"
    )
    for line in (text or "").splitlines():
        match = pattern.match(line.strip())
        if not match:
            continue
        reason = (match.group(1) or match.group(2) or "").strip().strip("\"'").strip()
        if len(reason) >= min_chars:
            return reason[:200]
    return None


def budget_decision(
    agent_type, ctx_tokens, window_calls, cmd_or_path,
    tool_name="Bash", loaded_skills=(), params=None,
):
    """Remind the main session of the read size rule (``main_budget`` params)
    once its context is expensive and a window holds several hands-on calls;
    never refuses a call.

    ``loaded_skills`` are the skills this session loaded; a session running a
    ``main_only_skills`` skill works in main by design and is never reminded.
    """
    if agent_type:
        return {"decision": "allow"}
    p = _merged_params(params)
    main_only = [s for s in loaded_skills or () if s in p["main_only_skills"]]
    if main_only:
        return {"decision": "allow", "reason": "main-only skill %s loaded" % main_only[0]}
    budget = p["main_budget"]
    if ctx_tokens <= budget["remind_above_context_tokens"]:
        return {"decision": "allow"}
    if tool_call_class(tool_name, cmd_or_path, p) in (EXEMPT, WAIT_FOR):
        return {"decision": "allow"}
    if window_calls >= budget["remind_from_window_calls"]:
        tokens = budget["delegate_above_result_tokens"]
        return {
            "decision": "remind",
            "message": _BUDGET_REMIND.format(
                calls=window_calls,
                ctx=int(round(ctx_tokens / 1000.0)),
                tokens=tokens,
                kb=int(round(tokens * budget["result_chars_per_token"] / 1000.0)),
            ),
        }
    return {"decision": "allow"}


# ---------------------------------------------------------------------------
# Agent budget, skill load, and declared-check gates (v7).
#
# Work agents are budgeted by context size and cumulative cost, not by tool
# calls: measured 2026-09-15..18 over 285 code-writing agents, a turn gets dearer only
# through context ($0.050 at turns 1-10, $0.089 at 41-60), the median
# code-writing agent makes its first edit at turn 34, and continuing a stopped agent
# costs $0.038/turn against $1.44 for a replacement. Search/probe agents, whose
# cost is the call and not the context, keep call caps.
# ---------------------------------------------------------------------------

DEFAULT_PARAMS = {
    "plan_simplify": {"fan_out_min_words": 1200, "fan_out_min_agents": 2},
    "parallel": {"split_above_minutes": 60},
    "design_gate": {"small_max_lines": 50},
    "work_agent_types": ["builder", "reviewer"],
    "context_soft": 150000,
    "context_hard": 220000,
    "cost_ceiling_usd": {"default": 6, "builder": 25},
    # Types absent from both work_agent_types and call_caps are uncapped.
    "call_caps": {
        "scout": {"soft": 12, "hard": 18},
        "prod-probe": {"soft": 25, "hard": 40},
    },
    # A `sleep` shorter than this paces requests; this long or longer is a poll.
    "poll_sleep_min_seconds": 5,
    # A detached or background script run names at least this many outcomes in `# OUTCOMES:`.
    "outcomes_min_pairs": 2,
    "wait_shows_min_minutes": 60,
    # A subagent's foreground wait-for: --max at most this, and the Bash call's
    # timeout at least (--max + 30) s, never above bash_timeout_max_ms.
    "wait_for_max_seconds": 570,
    "bash_timeout_max_ms": 600000,
    "skill_bytes_threshold": 12000,
    # An override marker needs a reason of at least this many characters.
    "override_reason_min_chars": 8,
    "process_skills": [
        "orchestrate",
        "workflow-authoring",
        "artifact-design",
        "artifact-capabilities",
        "dialogue-to-knowledge",
    ],
    # Skills whose whole procedure runs in the main session by design; the
    # budget gate does not count calls in a session that loaded one.
    "main_only_skills": ["dialogue-to-knowledge", "retro"],
    # main-budget-gate reminder: trigger and the read size rule it states
    # (measurement in orchestrate-params.json main_budget._doc).
    "main_budget": {
        "remind_above_context_tokens": 80000,
        "remind_from_window_calls": 4,
        "delegate_above_result_tokens": 20000,
        "delegate_above_requests": 7,
        "result_chars_per_token": 2.25,
    },
    "process_skill_globs": ["orchestrate-*", "process-*", "*-process", "workflow-*"],
    # Who may spawn whom, by the type of the SPAWNING agent. "*" means every
    # type the gate otherwise allows; "default" covers types not listed. A
    # {"allow": ..., "deny": {type: reason}} entry refuses the listed types
    # with their own reason.
    "spawn_rights": {
        "main": {
            "allow": [
                "builder",
                "reviewer",
                "scout",
                "prod-probe",
                "watcher",
                "claude-code-guide",
            ],
            "deny": {
                "Plan": (
                    "`Plan` is the harness's generic architect and skips the plan"
                    " contract (spec note, premises, lenses). Write the plan in the"
                    " main session with the `superpowers-writing-plans-psilon`"
                    " skill; spawn `orch:scout` for code facts and `orch:reviewer`"
                    " for the /simplify lenses."
                ),
                "Explore": (
                    "`Explore` is the harness's generic explorer without the"
                    " bounded 8-question brief; spawn `orch:scout` for code facts."
                ),
            },
        },
        "builder": ["scout"],
        "reviewer": ["scout"],
        "default": [],
    },
    # The model of an agent comes from its definition. Listed exceptions only,
    # keyed spawning type -> requested type -> the models that spawner may ask
    # for. The main session is never restricted.
    "model_override_rights": {},
    # Read by the orchestrate skill: fix rounds per task, independent reviewers.
    "build": {"fix_rounds_max": 2, "reviewers": 2},
    # Offline experiment (offline_decision). Programs that are a control plane
    # or a remote shell are refused whatever they are asked to do; clients that
    # are equally useful locally are refused only for a remote target, and for
    # HTTP only when the call writes.
    "offline": {
        "denied_heads": [
            "kubectl", "helm", "flux", "argocd", "ssh", "scp", "sftp",
            "terraform", "aws", "gcloud", "az", "vercel", "supabase", "doctl",
        ],
        "denied_subcommands": {
            "git": ["push"],
            "docker": ["push", "login"],
            "gh": {
                "allow_only": [
                    "pr view", "pr list", "pr checks", "pr diff",
                    "run view", "run list", "issue view", "issue list",
                    "repo view", "api",
                ]
            },
        },
        "gh_api_write_flags": ["-X", "--method", "-f", "-F"],
        "db_clients": [
            "clickhouse-client", "clickhouse", "psql", "redis-cli", "kcat",
            "mysql", "mongosh",
        ],
        "db_host_flags": ["--host", "-h", "-b", "--broker-list"],
        "http_clients": ["curl", "wget", "http", "https", "httpie"],
        "local_hosts": ["localhost", "127.0.0.1", "::1", "host.docker.internal"],
    },
    # Loop-cost gate (loop_cost_decision): minutes waited on long Bash
    # commands per repository. Set from no prior default; the backtest
    # numbers are in ORIGINS.md.
    "fresh_reader": {"query_clients": ["clickhouse-client", "psql", "mysql", "fdbcli", "mongosh"]},
    "loop_cost": {
        "long_command_min_seconds": 120,
        "window_seconds": 21600,
        "cumulative_budget_seconds": 1800,
        "cumulative_own_runs": 2,
        "repeat_count": 3,
        "compact_stale_rows": 200,
    },
    # Headroom gate (headroom_decision): memory a process started by kubectl
    # exec adds against the container's free memory. Assumed values; see the
    # _doc in orchestrate-params.json and ORIGINS.md.
    "headroom": {
        "jvm_overhead_bytes": 201326592,
        "process_floor_bytes": 33554432,
        "near_miss_factor": 2,
        "read_timeout_seconds": 3.5,
        "jvm_launchers": ["java", "kafka-*.sh", "zookeeper-*.sh"],
    },
    "destructive": {
        "ours_paths": ["/tmp/", "tmp/", ".worktrees/", "~/.claude/tmp/", "~/Library/Caches/"],
        "ours_labels": ["orch.session"],
        "sql_clients": ["psql", "mysql", "sqlite3", "clickhouse-client", "clickhouse", "clickhouse-local", "mongosh"],
        "plan_max_lines": 40,
        "plan_max_bytes": 4000,
        "command_max_bytes": 65536,
        "ask_in_bypass": False,
        "approvals_dir": "~/.claude/approvals",
    },
}

# Agent types whose stop text may offer the checkpoint-commit path: they own a
# task branch. Every other type is told to write files only.
_COMMIT_TYPES = frozenset({"builder"})

_COMMIT_EXIT = (
    "Write your handoff to a *.md file with the Write tool, and separately run: "
    "bash ~/.claude/hooks/handoff.sh [optional-slug] to commit whatever is on disk. "
    "Do both, in either order. Nothing else runs until you do."
)
_FILE_EXIT = (
    "Write your handoff/report to a *.md file with the Write tool - that is the only "
    "thing that runs. Do not run git add, git commit or handoff.sh: this agent type "
    "does not commit. The *.md Write stays available for as many attempts as it takes."
)

_CONTEXT_REMIND = (
    "Context budget: this {agent} is at {ctx}k tokens of context (soft threshold "
    "{soft}k) and ${cost} spent. Tool calls are not limited - context is. If more than "
    "~15 turns of work remain, write the handoff now and let a fresh agent take the "
    "rest; otherwise finish the deliverable here. Read by pointer, do not re-read "
    "files you have already seen, and keep command output bounded."
)
_CONTEXT_STOP = (
    "Context budget spent for this {agent}: {ctx}k tokens (hard threshold {hard}k), "
    "${cost} spent. Everything from here is charged at the most expensive context this "
    "agent will ever have, so the phase ends here and continues in a fresh agent. "
)
_COST_STOP = (
    "Cost ceiling reached for this {agent}: ${cost} spent (ceiling ${ceiling}), {ctx}k "
    "context. The phase ends here and continues in a fresh agent. "
)
_CALLS_REMIND = (
    "Turn budget for this {agent} agent: {calls} tool calls used, soft cap {soft}, hard "
    "cap {hard}, {left} calls left before every tool but the handoff is denied. If the "
    "deliverable is reachable within the calls left, finish it now. Otherwise stop "
    "exploring and write the handoff with the exact next step."
)
_CALLS_STOP = "Hard turn cap reached for {agent} ({calls}/{hard} tool calls). "


def load_params():
    """orchestrate-params.json next to this module, or the built-in defaults
    when it is missing or unreadable."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "orchestrate-params.json")) as fh:
            return json.load(fh)
    except Exception:
        return dict(DEFAULT_PARAMS)


def _merged_params(params):
    """Overlay caller-supplied params on the built-in defaults (one level deep
    for the nested maps), so a partial or missing file never loses a key."""
    merged = dict(DEFAULT_PARAMS)
    for key, value in (params or {}).items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            nested = dict(merged[key])
            nested.update({k: v for k, v in value.items() if not k.startswith("_")})
            merged[key] = nested
        else:
            merged[key] = value
    return merged


_PLAN_REVIEW_MISSING = (
    "run /simplify on the plan (reuse, simplification, efficiency, altitude, "
    "premises), write the findings to %s after the last plan rewrite, rework the "
    "plan from them"
)
_LENS_PROMPT = (
    "through a lens agent whose first message carries the full path `%s` and the "
    "literal `/simplify`; it writes %s, an empty file when it finds nothing"
)
_DESIGN_REVIEW_MISSING = (
    "run /simplify on the design (reuse, simplification, efficiency, altitude, "
    "premises) " + _LENS_PROMPT + ", after the last DESIGN.md change"
)
_HANDOFF_REVIEW_MISSING = (
    "%s is missing: a handoff builder at the design stage is spawned only after "
    "step 2 ran on the design; run /simplify on it " + _LENS_PROMPT + ", and put "
    "both findings sets (review-design.md, DESIGN.simplify.md) into the handoff prompt"
)
_PLAN_FAN_OUT_MISSING = (
    "the %s has %d words, at or above plan_simplify.fan_out_min_words = %d, so "
    "/simplify needs at least %d lens agents spawned by the main session, each "
    "lens prompt naming the path `%s`; found %d agents at spawn depth 1 "
    "naming it. Spawn the lens reviewers from the main session (`orch:reviewer`, "
    "one lens or lens pair each, in one message); a subagent may not fan out"
)
_GO_AHEAD = re.compile(r"\Adesign reviewed\b.*proceed to code", re.I | re.S)
_BUILDER_TYPE = re.compile(r"^(orch:)?builder$")
_WORKSPACE_LINE = re.compile(r"^workspace:\s*(\S+)", re.M)


def plan_review_path(plan):
    return plan[: -len(".md")] + ".simplify.md"


def design_gate_target(tool, tool_input, recipient_type=None, recipient_prompt=""):
    """Which builder design a tool call moves into code: (DESIGN.md path, kind) or None.

    - SendMessage to a builder whose trimmed message starts with `design
      reviewed` and contains `proceed to code` (any case; the orchestrate
      template's go-ahead, so a message that only mentions the phrase passes);
      the builder is recipient_type (`builder` or `orch:builder`), recipient_prompt its
      first user message: kind "design", the simplify pass must be fresh.
    - Agent spawning a builder whose prompt carries `handoff:`: kind "handoff",
      the simplify file must exist (the builder edits DESIGN.md after the pass).
    The design is `<workspace>/orch-notes/DESIGN.md`, `<workspace>` the first
    token of the builder prompt's `workspace:` line; no such line: None."""
    if tool == "SendMessage":
        if not _GO_AHEAD.search((tool_input.get("message") or "").strip()):
            return None
        builder, prompt, kind = recipient_type, recipient_prompt, "design"
    elif tool == "Agent":
        prompt = tool_input.get("prompt") or ""
        if "handoff:" not in prompt:
            return None
        builder, kind = tool_input.get("subagent_type"), "handoff"
    else:
        return None
    match = _WORKSPACE_LINE.search(prompt or "")
    if not _BUILDER_TYPE.match(builder or "") or not match:
        return None
    return os.path.join(match.group(1), "orch-notes", "DESIGN.md"), kind


# The three opening lines of a plan the owner approves. The labels are the contract between the plan skill
# and this gate; the values are in whatever language the owner reads.
PLAN_HEAD_LINES = 6
_PLAN_MARKS = "*_`>#- \t"
_PLACEHOLDER_RE = re.compile(r"^(?:\[[^\]]*\]|<[^>]*>)$")
_CONTINUATION_RE = re.compile(r"^(?:\s+\S|[-*+] |\d+[.)] )")
_PLAN_LINES_REASON = (
    "Refused by plan-simplify-gate: the plan must open, within its first %d head lines (non-blank lines that "
    "are not the list or indented lines under a label), with three plain lines the owner reads before "
    "approving. Missing or empty: {missing} Keep the labels exactly as written, in English; write the content "
    "in the language of your replies to the owner. A value that is only markdown marks or wholly a bracketed "
    "placeholder counts as empty. Then call ExitPlanMode again."
) % PLAN_HEAD_LINES
# key -> (label, property the refusal names); the plan skill carries the same property text.
_PLAN_LINE_PROPERTY = {
    "task": ("task", "a line `Task:` followed by what is made and what the requester will do with the result;"),
    "done_when": ("done when", "a line `Done when:` followed by the one observation, at whoever uses the "
                               "result, that shows the result does that job;"),
    "existing": ("existing", "a line `Existing:` under `Done when:`. `Existing:` says what the project already "
                 "has for each thing this plan defines, counts or builds (a term, a metric, a mechanism, a "
                 "screen). Start from the word as the owner and the screens use it, not from a name coined in "
                 "this plan. Find where the project fixes it: the decision or semantics record that the "
                 "repository's AGENTS.md names, searched by the owner's word and by the data source, then the "
                 "code that shows it; cite path:line. Then one of: `as is`; `changed for all: <every place that "
                 "changes, in this plan>`; `new and distinct: <a name that does not contain the old one>, "
                 "differs by <the fact, with a number>`. A meaning changed only inside the new work is none of "
                 "the three. `Existing: none` only with the words searched and the files read. The value may be "
                 "a list under the label."),
}
_PLAN_LABELS = {label: key for key, (label, _) in _PLAN_LINE_PROPERTY.items()}


def _plan_label(line):
    label, sep, value = line.strip().lstrip(_PLAN_MARKS).partition(":")
    key = _PLAN_LABELS.get(label.strip(_PLAN_MARKS).strip().lower()) if sep else None
    return key, value


def plan_head_lines(text):
    """{label key: value} from the opening head lines of a plan. A label's value is the rest of its line plus
    its continuation: list items or indented lines directly under it (after at most one blank line), up to a
    blank line, a heading or another label; continuation lines are not head lines. A value is "" when absent,
    when only markdown marks remain, or when the line is wholly a placeholder (`[...]`, `<...>`) with no
    continuation. Marks around the label are ignored; the value loses only the label's closing emphasis."""
    found = {key: "" for key in _PLAN_LINE_PROPERTY}
    head, current, blanks, cont = 0, None, 0, False
    for line in (text or "").splitlines():
        if not line.strip():
            blanks += 1
            if cont or blanks > 1:
                current = None
            continue
        key, value = _plan_label(line)
        if current and not key and _CONTINUATION_RE.match(line):
            found[current] += "\n" + line.strip()
            cont, blanks = True, 0
            continue
        head += 1
        if head > PLAN_HEAD_LINES:
            break
        current, cont, blanks = None, False, 0
        if key and not found[key]:
            bare = value.strip(_PLAN_MARKS).strip()
            placeholder = bare and _PLACEHOLDER_RE.match(value.strip(" *_`"))
            found[key] = "" if placeholder else (value.lstrip("*_").strip() if bare else "")
            current = key
    return {key: v.strip() if v.strip(_PLAN_MARKS + "\n").strip() else "" for key, v in found.items()}


def plan_lines_decision(text):
    """Refusal naming each missing opening line with its property, or None."""
    found = plan_head_lines(text)
    missing = [prop for key, (_, prop) in _PLAN_LINE_PROPERTY.items() if not found[key]]
    return _PLAN_LINES_REASON.format(missing=" ".join(missing)) if missing else None


# Measured refusal (retro-evals runs/case76-askq/refusal.txt, CASE-76): replays 0/3 -> 2/3; keep it verbatim.
_ASK_EXISTING_REASON = "Refused by ask-existing-gate: a question to the owner that offers how to define, count or label something, or which mechanism to build or use, must say in its stem what the project already has for it: a line `Existing: <path:line> <the meaning or mechanism in force, in the owner's words>`, found in the decision or semantics record the repository's AGENTS.md names and in the code that shows it. The option that keeps it unchanged comes first. An option that departs from it is one of: `changed for all` (it names every place that changes) or `new and distinct` (a name that does not contain the old one, and the fact, with a number, by which it differs); a meaning changed only inside the new work is not offered. A question that offers nothing of that kind (a confirmation, a permission, a priority) adds the clause `existing: n/a` to `metadata.source` instead (clauses separated by `;`, the ones already there kept). Then call AskUserQuestion again."


def _existing_value(text):
    """Non-empty `Existing:` value of text that starts with the label, by the plan gate's value rule."""
    return _plan_label(text)[0] == "existing" and bool(plan_head_lines(text)["existing"])


_ASK_SPEND_REASON = (
    "Refused by ask-existing-gate (spend rule): this question asks the owner to approve spending company money"
    " inside a question about something else, or without the spend stated. Ask the spend as its own question: one"
    " question in the call, whose stem has a line `Spend: <sum>, ceiling <max>; account: <where it is paid from>,"
    " left <balance after>; later: <renewals, monthly fees, or none>`, and the clause `existing: n/a` in `metadata.source` (clauses separated by `;`, the ones already there kept)."
    " Past the ceiling, stop and ask again. If the question spends nothing of ours, reword the stem or option so"
    " it says who pays or that nothing is bought (a model, labelling or eval run on the agent's own login or"
    " subscription charges nothing: say so); never write a `Spend:` line for a spend that does not exist."
    " Then call AskUserQuestion again."
)

# A wide prefilter: a currency amount or a pay/buy/rent/price word family (RU/EN, prefixed verbs and nouns
# included) at a word start. Negation is not read: «не больше 507 USD» is a ceiling. The model judge decides.
_SPEND_WORD_RE = re.compile(
    r"(?<![^\W\d_])(?:(?:за|до|при|вы|пере|по)?куп|(?:о|до|за|у|пере)?плат[аиеяюч]|оплач|платн|плат[её]ж"
    r"|подписк|продл|(?:по|за)?трат|стоим|стоит|бюджет|приобре|аренд|тариф|ценник|заказ(?!чик)|зарегистрир\w*\s+(?:\d|домен)|регистрир\w*\s+(?:\d|домен)"
    r"|пополн(?:ить|им|яем|ение|ения)(?![^\W\d_])|расход(?:а|ы|ов|у|ом|е)?\s+(?:на\s|в\s+(?:день|месяц|год)|денег|\d)|дороже|дешевле|подорож"
    r"|цен(?:а|е|у|ы|ой)(?![^\W\d_])"
    r"|buy|bought|purchas|pay|paid|cost|charg|subscri|renew|budget|spend|billing|rent|leased?(?![^\W\d_])|tariff|upgrad"
    r"|order(?:ed|ing)?\s+(?:\d|new|more|extra|another|an?\s)|register(?:s|ed|ing)?\s+(?:(?:an?|the|new|more|our)\s+)?(?:\d|domains?(?![^\W\d_]))|(?:fees?|price|pricing|pricier|cheaper|expensive|top[- ]?up)"
    r"(?![^\W\d_]))",
    re.I,
)
_CURRENCY_RE = re.compile(
    r"[$€₽£]\s?\d|(?<![^\W\d_])(?:usd|eur|gbp|rub)\s?\d"
    r"|\d[\d\s.,]*\s?(?:[kк]\s?)?(?:usd|eur|gbp|руб|долл|dollar|euro|евро|pound|бакс|[$€₽£])",
    re.I,
)
# One `Spend:` line, each slot with a value: sum and ceiling hold a number; account, left and later hold
# text that is not a bracketed template value or a stand-in for one.
_SPEND_LINE_RE = re.compile(
    r"^\s*\**Spend:\**\s*(?P<sum>.*?)[,;]\s*ceiling\s+(?P<ceiling>.*?)[,;]\s*account:\s*(?P<account>.*?)[,;]"
    r"\s*left\s+(?P<left>.*?)[,;]\s*later:\s*(?P<later>.*?)\s*$",
    re.I | re.M,
)
_SPEND_EMPTY_RE = re.compile(r"^(?:<[^>]*>|\?+|-+|unknown|tbd|n/?a|неизвестно)?$", re.I)
_SPEND_NO_ACCOUNT_RE = re.compile(r"^(?:none|нет)$", re.I)

SPEND_JUDGE_PROMPT = (
    "Below is a question an AI agent asks its owner, with its options, as JSON. Answer one question: does the"
    " question stem or any option, if chosen, make our company pay money that is actually charged (a purchase,"
    " a rent or a higher tariff, a paid outside service, a model call billed to a metered API key)? Not a spend"
    " of ours: a client's payment, invoice or subscription; a purchase made in the past or already running; a"
    " statement that something needs payment without proposing that we pay; tokens, time, CPU or disk of what"
    " we already have with no new charge in money. A model, labelling, eval or replay run is a spend only when"
    " the text says it is billed to a metered API key or a paid outside service; when the text names no payer,"
    " or names the agent's CLI, login or subscription, its dollar figure is consumption of an already paid"
    " subscription, not a spend. Judge each option by what choosing it does: when the agent then buys something"
    " or we become committed to pay, it is a spend; when the text only notes that the owner could buy something"
    " on his own and choosing the option buys nothing, it is not. Answer true only when the words themselves"
    " propose that we pay; do not infer a charge the text does not state."
    ' Respond with JSON only: {{"spend": true|false, "sentence": "<the words that commit the money, or empty>"}}.'
    "\n\nQUESTION:\n{question}"
)


def _ask_texts(tool_input):
    """Every stem, option label and option description of an AskUserQuestion input."""
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    texts = []
    for q in questions if isinstance(questions, list) else []:
        if not isinstance(q, dict):
            continue
        texts.append(q.get("question"))
        for o in q.get("options") if isinstance(q.get("options"), list) else []:
            if isinstance(o, dict):
                texts += [o.get("label"), o.get("description")]
    return [t for t in texts if isinstance(t, str) and t.strip()]


def spend_candidate(tool_input):
    """The question may commit money: some text holds a currency amount or a pay/buy word."""
    return any(_CURRENCY_RE.search(t) or _SPEND_WORD_RE.search(t) for t in _ask_texts(tool_input))


def spend_judge_prompt(tool_input):
    """The AskUserQuestion judge prompt: the spend question, plus the duration question (``_DURATION_QUESTION``,
    the same one the reply judge asks) when ``ask_duration_candidate`` matches."""
    questions = [
        {"question": q.get("question"), "options": [
            {"label": o.get("label"), "description": o.get("description")}
            for o in (q.get("options") or []) if isinstance(o, dict)]}
        for q in tool_input.get("questions") or [] if isinstance(q, dict)]
    prompt = SPEND_JUDGE_PROMPT.format(question=json.dumps(questions, ensure_ascii=False, indent=1))
    duration = ask_duration_candidate(tool_input)
    if not duration:
        return prompt
    return (prompt + "\n\nAnswer one more question about the same text.\n"
            + _DURATION_QUESTION.format(label="2", sentence=duration.replace('"', "'"))
            + 'Add two keys to the same JSON object: "duration_sentence": "<the duration sentence quoted, at most 15 '
            'words, or empty>", "duration": true|false.')


def judge_result_text(cli_stdout):
    """The answer text of a `claude -p --output-format json` run, stripped, or None for a failed run."""
    try:
        envelope = json.loads(cli_stdout)
    except ValueError:
        return None
    if not isinstance(envelope, dict) or envelope.get("is_error") or not isinstance(envelope.get("result"), str):
        return None
    return envelope["result"].strip()


def _judge_object(cli_stdout):
    """The JSON object a `claude -p --output-format json` run answered, or None."""
    result = judge_result_text(cli_stdout)
    if result is None:
        return None
    fenced = _JSON_FENCE_RE.match(result)
    try:
        verdict = json.loads(fenced.group(1) if fenced else result)
    except ValueError:
        return None
    return verdict if isinstance(verdict, dict) else None


def parse_spend_verdict(cli_stdout):
    """{"spend": bool, "sentence": str} from the spend judge's output, or None (the gate then fails open)."""
    verdict = _judge_object(cli_stdout)
    if verdict is None or not isinstance(verdict.get("spend"), bool):
        return None
    return {"spend": verdict["spend"], "sentence": str(verdict.get("sentence") or ""),
            "duration": verdict.get("duration") is True, "duration_sentence": str(verdict.get("duration_sentence") or "")}


def spend_stated(tool_input):
    """The call is one question whose stem carries a `Spend:` line with every slot filled."""
    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
    if not isinstance(questions, list) or len(questions) != 1 or not isinstance(questions[0], dict):
        return False
    stem = questions[0].get("question")
    for line in _SPEND_LINE_RE.finditer(stem if isinstance(stem, str) else ""):
        slots = {k: v.strip(" *_`.") for k, v in line.groupdict().items()}
        if (all(not _SPEND_EMPTY_RE.match(v) for v in slots.values()) and not _SPEND_NO_ACCOUNT_RE.match(slots["account"])
                and all(re.search(r"\d", slots[k]) for k in ("sum", "ceiling"))):
            return True
    return False


def source_clauses(tool_input):
    """The clauses of an AskUserQuestion ``metadata.source``: ``key: value`` parts separated by ``;``, in any
    order, keys case-folded, values stripped; the one grammar of the field every AskUserQuestion rule reads.
    A part without a colon is no clause; an absent or non-string field has none."""
    metadata = tool_input.get("metadata") if isinstance(tool_input, dict) else None
    source = metadata.get("source") if isinstance(metadata, dict) else None
    clauses = {}
    for part in source.split(";") if isinstance(source, str) else ():
        key, colon, value = part.partition(":")
        if colon and key.strip():
            clauses.setdefault(key.strip().lower(), value.strip())
    return clauses


def ask_existing_decision(tool_input, spend=None):
    """AskUserQuestion gate, one refusal at a time. Spend rule first: when the judge ``spend`` verdict
    (``parse_spend_verdict``; None when not judged or failed: fail open) says the question commits our
    money and the call is not one question with a full `Spend:` stem line, the spend refusal. Then rule
    `duration`: ``duration_return`` over ``ask_duration_candidate`` and the same verdict (its `duration` key),
    the reply-lint return body naming the question. The spend verdict counts only for a ``spend_candidate``:
    a dialog judged for its days alone is not refused on spend. Then the `Existing:` rule: None when ``source_clauses`` hold `existing: n/a` or a line of some
    question stem starts with a non-empty `Existing:`; else the measured refusal. A citation only in
    metadata does not pass: the owner never sees metadata. Fails open (None) on an input with no
    non-empty string stem: a harness shape change must not block every question to the owner."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if (isinstance(spend, dict) and spend.get("spend") is True and spend_candidate(tool_input)
            and not spend_stated(tool_input)):
        return _ASK_SPEND_REASON
    duration = duration_return(ask_duration_candidate(tool_input), spend, _ASK_DURATION_REASON)
    if duration:
        return duration
    if re.match(r"n/a\b", source_clauses(tool_input).get("existing", ""), re.I):
        return None
    questions = tool_input.get("questions")
    stems = [q.get("question") for q in questions if isinstance(q, dict)] if isinstance(questions, list) else []
    stems = [s for s in stems if isinstance(s, str) and s.strip()]
    if not stems:
        return None
    for stem in stems:
        lines = stem.splitlines()
        if any(_existing_value("\n".join(lines[i:])) for i in range(len(lines))):
            return None
    return _ASK_EXISTING_REASON


def plan_simplify_decision(plan, words, plan_changed, review_mtime, agents_seen, params=None, kind="plan"):
    """Simplify gate over observed facts: a refusal message, or None.

    kind "plan" (ExitPlanMode), "design" (`proceed to code` to a builder) or
    "handoff" (a builder spawned from a handoff). "plan" and "design" need a
    `.simplify.md` written at or after plan_changed (the caller's moment of the
    last relevant change); "handoff" needs it to exist only. A plan of at least
    fan_out_min_words words also needs fan_out_min_agents lens agents spawned by
    the main session and naming the plan. One refusal names every unmet
    condition."""
    unmet = []
    review = plan_review_path(plan)
    if kind == "handoff":
        if review_mtime is None:
            unmet.append(_HANDOFF_REVIEW_MISSING % (review, plan, review))
    elif review_mtime is None or review_mtime < plan_changed:
        unmet.append(_PLAN_REVIEW_MISSING % review if kind == "plan"
                     else _DESIGN_REVIEW_MISSING % (plan, review))
    rule = _merged_params(params)["plan_simplify"]
    min_words, min_agents = rule["fan_out_min_words"], rule["fan_out_min_agents"]
    if words >= min_words and agents_seen < min_agents:
        noun = "plan" if kind == "plan" else "design"
        unmet.append(_PLAN_FAN_OUT_MISSING % (noun, words, min_words, min_agents, plan, agents_seen))
    if not unmet:
        return None
    tail = "then call ExitPlanMode again" if kind == "plan" else "then retry"
    return "plan-simplify-gate: %s: %s; %s." % (plan, "; ".join(unmet), tail)


def _cost_ceiling(agent_type, params):
    ceilings = params.get("cost_ceiling_usd") or {}
    if agent_type in ceilings:
        return ceilings[agent_type]
    return ceilings.get("default")


def _exit_text(agent_type):
    return _COMMIT_EXIT if agent_type in _COMMIT_TYPES else _FILE_EXIT


def agent_budget_decision(context_tokens, cost_usd, calls, agent_type, params=None):
    """Decide whether an agent may keep working.

    Returns ``{"decision": "allow"}``, ``{"decision": "remind", "message": ...}``
    or ``{"decision": "stop", "reason": ...}``. Work types are judged on
    context size and cumulative cost; call-capped types on tool calls; any
    other type is allowed.
    """
    p = _merged_params(params)
    agent_type = agent_type_name(agent_type)
    ctx = int(context_tokens or 0)
    cost = float(cost_usd or 0.0)
    calls = int(calls or 0)
    ctx_k = int(round(ctx / 1000.0))
    cost_s = "%.2f" % cost

    if agent_type in (p.get("work_agent_types") or []):
        ceiling = _cost_ceiling(agent_type, p)
        if ceiling is not None and cost >= ceiling:
            return {
                "decision": "stop",
                "reason": _COST_STOP.format(
                    agent=agent_type, cost=cost_s, ceiling=ceiling, ctx=ctx_k
                )
                + _exit_text(agent_type),
            }
        if ctx >= p["context_hard"]:
            return {
                "decision": "stop",
                "reason": _CONTEXT_STOP.format(
                    agent=agent_type,
                    ctx=ctx_k,
                    hard=int(round(p["context_hard"] / 1000.0)),
                    cost=cost_s,
                )
                + _exit_text(agent_type),
            }
        if ctx >= p["context_soft"]:
            return {
                "decision": "remind",
                "message": _CONTEXT_REMIND.format(
                    agent=agent_type,
                    ctx=ctx_k,
                    soft=int(round(p["context_soft"] / 1000.0)),
                    cost=cost_s,
                ),
            }
        return {"decision": "allow"}

    caps = (p.get("call_caps") or {}).get(agent_type)
    if caps:
        if calls >= caps["hard"]:
            return {
                "decision": "stop",
                "reason": _CALLS_STOP.format(
                    agent=agent_type, calls=calls, hard=caps["hard"]
                )
                + _exit_text(agent_type),
            }
        if calls >= caps["soft"]:
            return {
                "decision": "remind",
                "message": _CALLS_REMIND.format(
                    agent=agent_type,
                    calls=calls,
                    soft=caps["soft"],
                    hard=caps["hard"],
                    left=caps["hard"] - calls,
                ),
            }
    return {"decision": "allow"}


_SKILL_DENY = (
    "Expert skills are loaded by the agent that does the work, not by the main "
    "session: `{skill}` puts {on_load_bytes} bytes of instructions into this context on "
    "load (the threshold is {threshold} bytes), and its documents add up to {docs_kb}k if read in full, for the rest of the "
    "session. Hand the task to an `orch:builder` or `orch:prod-probe` agent; it loads the skill "
    "itself. If the main session really must read it, put "
    "`SKILL_LOAD_OVERRIDE: <reason>` in your message and request the skill again."
)

_SKILL_DOCS_CONTEXT = (
    "Skill `{skill}` loaded: {on_load_kb}k on load; its documents add up to "
    "{docs_kb}k if read in full."
)
_SKILL_DOCS_ADVICE = " Read one reference section at a time; delegate work that needs several."


def _is_process_skill(skill_name, params):
    name = (skill_name or "").strip()
    if name in (params.get("process_skills") or []):
        return True
    return any(
        fnmatch.fnmatch(name, pat) for pat in (params.get("process_skill_globs") or [])
    )


def skill_load_decision(
    is_main, skill_bytes, skill_name, params=None, override_reason=None, docs_bytes=0
):
    """Keep large expert skills out of the main session's context.

    ``skill_bytes`` is what the harness injects on load (SKILL.md);
    ``docs_bytes`` is every document the skill can send the agent to read.
    Denies only for the main session, only when the on-load size exceeds
    ``skill_bytes_threshold``, and only for skills that are not process skills.
    An override reason allows and is reported back so the hook can log it. An
    allowed main-session load whose documents exceed the threshold carries a
    ``context`` line with both sizes, plus reading advice unless the skill is a
    process or main-only skill, which run in the main session by design.
    """
    p = _merged_params(params)
    if not is_main:
        return {"decision": "allow"}
    sizes = {
        "skill": skill_name,
        "on_load_bytes": int(skill_bytes or 0),
        "threshold": p["skill_bytes_threshold"],
        "on_load_kb": int(round(int(skill_bytes or 0) / 1000.0)),
        "docs_kb": int(round(int(docs_bytes or 0) / 1000.0)),
    }
    threshold = p["skill_bytes_threshold"]
    decision = {"decision": "allow"}
    works_in_main = _is_process_skill(skill_name, p) or skill_name in p["main_only_skills"]
    if int(skill_bytes or 0) > threshold and not works_in_main:
        if not override_reason:
            return {"decision": "deny", "reason": _SKILL_DENY.format(**sizes)}
        decision["override"] = override_reason
    if int(docs_bytes or 0) > threshold:
        decision["context"] = _SKILL_DOCS_CONTEXT.format(**sizes) + (
            "" if works_in_main else _SKILL_DOCS_ADVICE
        )
    return decision


_CHECK_RETURN = (
    "You edited files and are finishing without running the declared check. Run it "
    "now: {check}. If it cannot run here, say so explicitly in your report and name "
    "what you verified instead."
)


FILE_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def scratch_path(path, cwd=""):
    """True when a written file is outside the change a check proves: the
    builder's notes (an ``orch-notes`` directory), git's own files, the system
    temp directories, ``/dev/null``, and a ``tmp`` directory below the agent's
    working directory ``cwd`` (above it a ``tmp`` component is where the
    repository itself lives). ``None``, a write with no known target, is not
    scratch."""
    if path is None:
        return False
    path = os.path.normpath(os.path.expanduser(path))
    if not path.startswith("/") and cwd:
        path = os.path.normpath(os.path.join(cwd, path))
    parts = path.split("/")
    if "orch-notes" in parts or ".git" in parts or path == "/dev/null" or path.endswith("/info/exclude"):
        return True
    if _inside(path, [r.rstrip("/") for r in _scratch_roots()]):
        return True
    base = os.path.normpath(cwd) if cwd else ""
    below = path[len(base) + 1:] if base and path.startswith(base + "/") else path
    return "tmp" in below.split("/")[:-1]


_FD_COPY_RE = re.compile(r"\d*>&(?:\d+|-)")  # 2>&1: a descriptor copy, no file
_BOTH_REDIRECT_RE = re.compile(r"&>(>?)")  # &>file: stdout and stderr into a file
_CLOBBER_RE = re.compile(r"(?<![>|])>\|(?!\|)")  # >|file: a redirect past noclobber
_REDIRECT_OPS = frozenset({">", ">>", "1>", "2>", "1>>", "2>>"})
_SED_INPLACE_ARG_RE = re.compile(r"^-[A-Za-z]*i|^--in-place")
# A heredoc fed to these is data their own redirect or operands write, or a
# commit message.
_HEREDOC_DATA_SINKS = frozenset({"cat", "tee"})
_MESSAGE_SUBCOMMANDS = frozenset({"commit", "tag", "notes"})
# Code in a non-Python interpreter heredoc that writes or runs something;
# without it the body only reads and prints.
_BODY_WRITE_RE = re.compile(
    r"\.write(?:_text|_bytes|lines)?\(|\bopen\([^)]*['\"][wax]\+?b?['\"]"
    r"|\.dump\(|\bos\.replace\(|\b(?:unlink|rename|rmtree|copy2?|copyfile|copytree|move"
    r"|makedirs|mkdir|remove|touch|system|run|call|check_call|check_output|Popen"
    r"|writeFile(?:Sync)?|appendFile(?:Sync)?)\("
)
# A quoted string in that code that names a file: it holds a slash or ends in an extension.
_PATH_LITERAL_RE = re.compile(r"""['"]([^'"\s]*/[^'"\s]*|[^'"\s/]+\.[A-Za-z]{1,6})['"]""")
# Python calls that write a file, by the argument that names it.
_PY_SECOND_ARG_WRITES = frozenset({"copy", "copy2", "copyfile", "copytree", "move", "rename", "replace"})
_PY_FIRST_ARG_WRITES = frozenset({"remove", "unlink", "rmtree"})
_PY_RECEIVER_WRITES = frozenset({"write_text", "write_bytes", "touch", "unlink"})
_PY_SHELL_CALLS = frozenset({"system", "run", "call", "check_call", "check_output", "Popen"})


def _write_operands(program, args):
    """Targets of the redirects, ``tee`` and ``sed -i`` of one segment, as written."""
    targets = []
    for i, arg in enumerate(args):
        if arg in _REDIRECT_OPS:
            if i + 1 < len(args):
                targets.append(args[i + 1])
        elif (m := _REDIRECT.match(arg)) and m.group(5) in (">", ">>") and m.group(6):
            targets.append(m.group(6))
    if program == "tee":
        targets += _path_args(args)
    elif program == "sed" and any(_SED_INPLACE_ARG_RE.match(a) for a in args):
        operands, scripted, skip = [], False, False
        for a in args:
            if skip:
                skip = False
            elif a in ("-e", "-f") or a.startswith(("--expression", "--file")):
                scripted, skip = True, "=" not in a  # the script that follows is no file written
            elif a and not _SED_INPLACE_ARG_RE.match(a):
                operands.append(a)
        operands = _path_args(operands)
        targets += operands if scripted else operands[1:]
    return targets


def _resolve_write(target, ctx):
    """A write target as an absolute path where its directory is known; as
    written when no directory was given and no cd ran; None, an unknown
    target, when it is relative after a cd the text does not resolve."""
    target = _substitute(target, ctx["vars"])
    if target.startswith("~"):
        target = os.path.expanduser(target)
    if not target.startswith("/") and ctx["dir"] is None:
        return None
    if not target.startswith("/") and ctx["dir"] and "$" not in target:
        target = os.path.join(ctx["dir"], target)
    return os.path.normpath(target)


def _dotted(node):
    """``os.path`` for an attribute chain of names, "" for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and (owner := _dotted(node.value)):
        return owner + "." + node.attr
    return ""


def _py_values(node, names, depth=0):
    """The strings a Python path expression can take: a literal, ``Path(...)``,
    ``os.path.join(...)``, ``/`` and a name bound only to such values (an
    assignment, a loop over a literal list). None when any value is not literal."""
    if depth > 8 or node is None:
        return None
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        values = []
        for bound in names.get(node.id) or [None]:
            more = _py_values(bound, names, depth + 1)
            if more is None:
                return None
            values += more
        return values
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        parts = [node.left, node.right]
    elif isinstance(node, ast.Call) and not node.keywords and _dotted(node.func) in (
        "Path", "pathlib.Path", "PurePath", "os.path.join"
    ):
        parts = node.args
    else:
        return None
    values = [""]
    for part in parts:
        more = _py_values(part, names, depth + 1)
        if more is None:
            return None
        values = [os.path.join(v, m) for v in values for m in more]
    return values


def _python_writes(tree, ctx):
    """Files a parsed Python body writes: the argument of each write call
    (``open`` in a writing mode, ``Path.write_text`` / ``write_bytes`` /
    ``touch`` / ``unlink``, ``shutil`` and ``os`` copies, moves and removals),
    resolved where it is a literal, None where it is not; a literal shell
    command it runs is read like a Bash command. A ``print(file=...)`` or
    ``.write`` goes to a handle whose ``open`` is the write."""
    names = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            value = None if isinstance(n, ast.AugAssign) else n.value
            for target in getattr(n, "targets", None) or [n.target]:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name):
                        names.setdefault(name.id, []).append(value if name is target else None)
        elif isinstance(n, (ast.For, ast.comprehension)):
            items = n.iter.elts if isinstance(n.iter, (ast.List, ast.Tuple, ast.Set)) else [None]
            for name in ast.walk(n.target):
                if isinstance(name, ast.Name):
                    names.setdefault(name.id, []).extend(items if name is n.target else [None])
    targets, writes = [], []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        func, args = n.func, n.args
        attr = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        owner = _dotted(func.value) if isinstance(func, ast.Attribute) else ""
        builtin = owner in ("io", "codecs") or isinstance(func, ast.Name)
        mode = args[1 if builtin else 0] if len(args) > builtin else next(
            (k.value for k in n.keywords if k.arg == "mode"), None)
        writing = mode is not None and not (  # a mode that is no literal may write
            isinstance(mode, ast.Constant) and not set(str(mode.value)) & set("wax+"))
        if attr == "open" and builtin and args and writing:
            targets.append(args[0])
        elif attr == "open" and not builtin and owner != "os" and writing:  # Path(...).open("w")
            targets.append(func.value)
        elif attr in _PY_RECEIVER_WRITES and owner not in ("os", "shutil"):
            targets.append(func.value)
        elif owner in ("os", "shutil") and attr in _PY_SECOND_ARG_WRITES and len(args) > 1:
            targets.append(args[1])
        elif owner in ("os", "shutil") and attr in _PY_FIRST_ARG_WRITES and args:
            targets.append(args[0])
        elif owner in ("os", "subprocess") and attr in _PY_SHELL_CALLS and args:
            words = args[0].elts if isinstance(args[0], (ast.List, ast.Tuple)) else [args[0]]
            values = [_py_values(w, names) for w in words]
            if all(v is not None and len(v) == 1 for v in values):
                text = values[0][0] if len(words) == 1 and not isinstance(args[0], ast.List) \
                    else shlex.join(v[0] for v in values)
                writes += bash_effects(text, ctx["dir"] or "")["writes"]
    for target in targets:
        values = _py_values(target, names)
        writes += [None] if values is None else [_resolve_write(v, ctx) for v in values]
    return writes


def _interpreter_writes(program, body, ctx):
    """Files an interpreter writes running ``body``: for Python the targets of
    its write calls (``_python_writes``); for other interpreters, or a body
    Python cannot parse, every path literal of a body that writes."""
    if program.startswith("python"):
        try:
            with warnings.catch_warnings():  # an escape a body leaves to Python is no finding here
                warnings.simplefilter("ignore")
                return _python_writes(ast.parse(body), ctx)
        except (SyntaxError, ValueError):
            pass
    if not _BODY_WRITE_RE.search(body):
        return []
    return [_resolve_write(t, ctx) for t in _PATH_LITERAL_RE.findall(body)] or [None]


def _heredoc_writes(program, args, body, ctx):
    """Files a heredoc body makes ``program`` write: None for an unknown target."""
    if program in _HEREDOC_DATA_SINKS or (
        program == "git" and args[:1] and args[0] in _MESSAGE_SUBCOMMANDS
    ):
        return []
    if program in _SHELLS:
        return bash_effects(body, ctx["dir"] or "")["writes"]
    if _INLINE_INTERPRETER_RE.match(program):
        return _interpreter_writes(program, body, ctx)
    return [None]


def bash_effects(command, cwd="", scripts=None):
    """What a Bash command does for the builder's check gate.

    ``check``: a segment runs ``check-run`` (the command word; text in a quoted
    string or a heredoc body is not a run). ``writes``: files written by a
    redirect, ``tee``, ``sed -i``, a heredoc fed (or piped from ``cat``) to a
    shell or an interpreter, or a shell or an interpreter running a script
    file this command or an earlier call wrote (``scripts``: bodies the
    session wrote earlier, by path; a shell's syntax check ``-n`` runs
    nothing); resolved against ``cwd`` and the cd's and
    ``NAME=`` bindings the command runs, a cd target taken as given; None
    where the target is unknown, a relative one after a cd the text does not
    resolve included. Other programs are not read for writes. ``wrote``: the heredoc
    bodies ``cat``/``tee`` wrote, by path, and None for a path the command
    wrote partly (redirect, ``sed -i``, ``tee``) or removed (``rm``): its kept
    body no longer holds. A target that does not resolve keeps nothing, and a
    run whose path does not resolve credits nothing. ``ran``: the bodies of the
    session-written script files the command runs (``_script_run``). A pure function of its arguments:
    it never reads the disk (a cd target is normalised, not resolved).
    """
    script, heredocs = _split_heredocs(command)
    bodies = [body for _, body, _ in heredocs]
    script = script.replace("\\\n", " ")
    script = _BOTH_REDIRECT_RE.sub(lambda m: " >" + m.group(1), _FD_COPY_RE.sub(" ", script))
    script = _CLOBBER_RE.sub(">", script)
    script = _BRACED_VAR_RE.sub(lambda m: "$" + m.group(1) + "\x01", script)
    ctx = _new_ctx(os.path.normpath(cwd) if cwd else "", 0, command,
                   {"TMPDIR": os.environ.get("TMPDIR") or "/tmp"})
    check, writes, wrote, piped, ran = False, [], {}, None, []
    known = dict(scripts or {})
    for tokens, before, after in _segments_meta(script):
        _scope(before, ctx)
        _chain_step(ctx, before)
        body = None
        for tok in tokens:
            if "<<" in tok and "<<<" not in tok:
                for _ in _HEREDOC_RE.finditer(tok):
                    taken = bodies.pop(0) if bodies else ""
                    if body is None and tok.startswith("<<"):
                        body = taken
        if _bind(tokens, ctx, before, after):
            continue
        words = [_substitute(t, ctx["vars"]) for t in tokens]
        program, args, _ = _command_head(words)
        if program in ("cd", "pushd", "popd"):
            _change_dir(program, args, ctx, before, after, tokens[:1] == ["!"], literal=True)
            continue
        check = check or program == "check-run"
        operands = [_resolve_write(t, ctx) for t in _write_operands(program, args)]
        writes += operands
        removed = [_resolve_write(a, ctx) for a in args if not a.startswith("-")] if program == "rm" else []
        whole = body is not None and program in _HEREDOC_DATA_SINKS and not any(a.startswith(">>") for a in args)
        for target in operands + removed:  # a partial write, an append or a removal: the kept body no longer holds
            if target is not None and not whole:
                known[target] = wrote[target] = None
        reads_code = program in _SHELLS or _INLINE_INTERPRETER_RE.match(program)
        if body is None and piped is not None and reads_code:
            body = piped
        piped = body if program in _HEREDOC_DATA_SINKS and _lone("|", after) else None
        run = _script_run(program, args, words) if body is None else None
        path = _resolve_write(run, ctx) if run else None
        kept = known.get(path) if path is not None else None
        if kept is not None:  # a script file this session (or this command) wrote
            ran.append(kept)
            if reads_code:
                writes += _heredoc_writes(program, args, kept, ctx)
        elif reads_code and path in known:  # its kept body was dropped: what it writes is unknown, an edit
            writes.append(None)
        if whole:
            for target in operands:
                if target is not None:
                    known[target] = wrote[target] = body
        if body is not None:
            writes += _heredoc_writes(program, args, body, ctx)
    return {"check": check, "writes": writes, "wrote": wrote, "ran": ran}


_SYNTAX_CHECK_RE = re.compile(r"^-[A-Za-z]*n[A-Za-z]*$")


def _script_run(program, args, tokens):
    """The path of the script file a segment runs: the file given to a shell or an interpreter (a shell's
    syntax check ``-n`` runs nothing), a path-named program, or either through ``check-run --``; else None."""
    if program == "check-run":
        inner = args[1:] if args[:1] == ["--"] else args
        if not inner:
            return None
        program, args, tokens = os.path.basename(inner[0]), inner[1:], inner
    if program in _SHELLS or _INLINE_INTERPRETER_RE.match(program):
        flags = []
        for arg in args:
            if not arg.startswith("-"):
                return None if program in _SHELLS and any(_SYNTAX_CHECK_RE.match(f) for f in flags) else arg
            flags.append(arg)
        return None
    head = tokens[len(tokens) - len(args) - 1] if len(tokens) > len(args) else ""
    return head if "/" in head else None


def builder_events(tool, tool_input, cwd="", scripts=None):
    """The check gate's events for one tool call: ``edit`` for a write outside
    scratch (``scratch_path``), whichever tool made it; ``check`` for a
    ``check-run`` command, else ``command``; ``script`` (``path``, ``body``)
    for each file the call wrote whole (Write, a heredoc into cat/tee), which
    the caller keeps as ``scripts`` for later calls (``bash_effects``), with
    body None for a kept file another edit tool changed or a command wrote
    partly or removed; the
    run event carries ``scripts``, the bodies of those files it runs. Reads
    and spawns give none."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool in FILE_EDIT_TOOLS:
        path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        events = [] if scratch_path(path, cwd) else [{"kind": "edit"}]
        if tool == "Write" and path:
            events.append({"kind": "script", "path": os.path.normpath(path),
                           "body": str(tool_input.get("content") or "")})
        elif path and (scripts or {}).get(os.path.normpath(path)) is not None:  # an edit drops the kept body
            events.append({"kind": "script", "path": os.path.normpath(path), "body": None})
        return events
    command = str(tool_input.get("command") or "") if tool == "Bash" else ""
    if not command:
        return []
    effects = bash_effects(command, cwd, scripts)
    events = [{"kind": "edit"}] if any(not scratch_path(w, cwd) for w in effects["writes"]) else []
    events += [{"kind": "script", "path": p, "body": b} for p, b in effects["wrote"].items()]
    run = {"kind": "check" if effects["check"] else "command", "command": command}
    if effects["ran"]:
        run["scripts"] = effects["ran"]
    return events + [run]


_CHECK_PREFIX_RE = re.compile(r"^\S*check-run\s+(?:--\s+)?")
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=\S*")
# The program a declared command starts with: a name or a path, never a word
# of prose (capitalised, a label ending in ':'), SQL (upper case), a flag or a placeholder.
_COMMAND_WORD_RE = re.compile(r"[~./_a-z][\w.~/+-]*(?<!:)")


def _spaced(text):
    return " ".join(text.split())


# Programs whose arguments are text they print, never a command they run.
_PRINTERS = frozenset({"echo", "printf"})


def executed_text(command, depth=0):
    """What a shell command executes, as one spaced string: heredoc bodies and
    comments dropped; ``;`` and newlines read as spaces; a quoted argument that
    holds whitespace (a message, a pattern, an echoed sentence) and every
    argument of ``echo`` / ``printf`` replaced by ``\\x02``; the script of
    ``sh -c`` / ``bash -c`` (also after ``check-run --``) read as a command.
    A declared span and a command are compared in this form, so a quoted
    ``"$test"`` in both still matches."""
    script = _split_heredocs(command or "")[0].replace("\\\n", " ")
    out = []
    for tokens, before, _ in _segments_meta(script):
        out += [p for p in before.split() if p not in (";", "\n")]
        printer = _command_head(tokens)[0] in _PRINTERS
        shell = None
        for i, tok in enumerate(tokens):
            if os.path.basename(tok) in _SHELLS:
                shell = i
            if printer and os.path.basename(tok) in _PRINTERS:
                out += [tok, "\x02"]
                break
            if shell is not None and i > shell and tokens[i - 1] == "-c" and depth < 4:
                out.append(executed_text(tok.replace("\\$", "$"), depth + 1))  # shlex keeps \$ in "..."
            elif any(ch.isspace() for ch in tok):
                out.append("\x02")
            else:
                out.append(tok)
    return _spaced(" ".join(out))


def check_spans(declared_check):
    """The declared commands of a ``check:`` line, without a check-run prefix:
    its backticked spans that start with a command word and give it
    arguments. A one-word span (a path, a file name, an identifier, a flag)
    or one that starts with prose, SQL or a placeholder declares no command."""
    spans = []
    for span in re.findall(r"`([^`\n]+)`", declared_check or ""):
        span = _spaced(_CHECK_PREFIX_RE.sub("", span.strip()))
        words = span.split()
        while words and _ASSIGNMENT_RE.fullmatch(words[0]):
            words = words[1:]
        if len(words) > 1 and _COMMAND_WORD_RE.fullmatch(words[0]):
            spans.append(span)
    return spans


def checks_decision(declared_check, events):
    """Return an agent once if its declared check never ran after its last edit.

    ``events`` is the ordered record of what the agent did (``builder_events``
    plus ``reminder`` for this hook's own earlier return). After the last edit
    the check ran when the executed text of a command or of a session-written
    script it runs (``executed_text``: not
    a heredoc body, a quoted message or pattern, an echoed line) contains the
    whole line, or every declared command of the line (``check_spans``)
    appears in the executed text of a command, through check-run or not; a
    line that declares none is settled by any ``check-run``. No declared
    check means allow, flagged ``undeclared``.
    """
    check = (declared_check or "").strip()
    if not check:
        return {"decision": "allow", "undeclared": True}
    literal = check.strip("`").strip()
    whole = executed_text(literal)
    spans = [executed_text(s) for s in check_spans(check)]

    last_edit = -1
    for i, event in enumerate(events or []):
        if event.get("kind") == "edit":
            last_edit = i
    if last_edit < 0:
        return {"decision": "allow"}

    commands, checked = [], False
    for event in (events or [])[last_edit + 1 :]:
        kind, command = event.get("kind"), event.get("command") or ""
        if kind == "reminder":
            return {"decision": "allow"}
        if kind in ("command", "check"):
            for text in [command, *event.get("scripts", ())]:
                executed = executed_text(text)
                if whole and whole in executed:
                    return {"decision": "allow"}
                commands.append(executed)
            checked = checked or kind == "check"
    if all(any(s in c for c in commands) for s in spans) if spans else checked:
        return {"decision": "allow"}
    return {"decision": "return", "message": _CHECK_RETURN.format(check=literal)}


# ---------------------------------------------------------------------------
# Spawn rights (v7): which agent type may spawn which.
# ---------------------------------------------------------------------------

# Requesting one of these is requesting no type at all: a ~45k-token base
# prompt per turn against ~16k for a typed agent (measured 2026-09-15).
_UNTYPED = frozenset({"", "general-purpose", "claude"})

_UNTYPED_REASON = (
    "Untyped subagent refused (45k-token base per turn). Name a type from the Agent "
    "tool's list whose description matches the work (orch types: "
    + ", ".join("`orch:%s`" % a for a in sorted(ORCH_AGENTS))
    + "). If none fits, the main session "
    "adds a line `AGENT_TYPE_OVERRIDE: <reason>` to the prompt (a reason is required)."
)

_SPAWN_REASON = (
    "Agent `{spawner}` may not spawn `{requested}`: {allowed}. Spawn rights are set "
    "per spawning type in ~/.claude/tools/orchestrate-params.json (`spawn_rights`) so "
    "that work stays on the agent that was given it. Do the part you were assigned and "
    "return what you cannot do as a question; only the main session may add a line "
    "`AGENT_TYPE_OVERRIDE: <reason>` to the prompt."
)

_MAIN_SPAWNER = "main"


def spawn_decision(spawner_type, requested_type, params=None):
    """Decide whether ``spawner_type`` may spawn ``requested_type``.

    ``spawner_type`` is the agent type of the caller and is empty for the main
    session. Rights come from the ``spawn_rights`` map: a list of allowed
    types, or ``"*"`` for every type the gate otherwise allows, or a dict
    ``{"allow": <list or "*">, "deny": {type: reason}}``; types absent from
    the map fall back to its ``default`` entry.
    """
    p = _merged_params(params)
    requested = agent_type_name(requested_type)
    if requested in _UNTYPED:
        return {"decision": "deny", "reason": _UNTYPED_REASON}

    rights = p.get("spawn_rights") or {}
    spawner = agent_type_name(spawner_type) or _MAIN_SPAWNER
    allowed = rights.get(spawner)
    if allowed is None:
        allowed = rights.get("default", [])
    if isinstance(allowed, dict):
        denied = allowed.get("deny") or {}
        if requested in denied:
            return {"decision": "deny", "reason": denied[requested]}
        allowed = allowed.get("allow")
    if allowed == "*" or requested in (allowed or []):
        return {"decision": "allow"}

    listed = ", ".join("`%s`" % agent_ref(a) for a in (allowed or []))
    phrase = ("it may spawn only " + listed) if listed else "it may not spawn agents"
    return {
        "decision": "deny",
        "reason": _SPAWN_REASON.format(
            spawner=agent_ref(spawner), requested=agent_ref(requested), allowed=phrase
        ),
    }


_SUBAGENT_OVERRIDE_REASON = (
    "AGENT_TYPE_OVERRIDE is honoured only in the main session: the main session "
    "spawns reviewers; return the request to main."
)


def spawn_gate_decision(spawner_type, requested_type, model, prompt, params=None):
    """The Agent-tool gate: spawn rights, model choice and brief, in that order.

    A prompt line ``AGENT_TYPE_OVERRIDE: <reason>`` turns a refusal into
    ``{"decision": "override", "reason": ...}`` for the main session only; a
    subagent carrying it is refused. A spawn the gate already allows stays a
    plain allow, so override records count only real bypasses."""
    reason = override_marker(prompt, "AGENT_TYPE_OVERRIDE", params)
    if reason and agent_type_name(spawner_type):
        return {"decision": "deny", "reason": _SUBAGENT_OVERRIDE_REASON}
    decision = spawn_decision(spawner_type, requested_type, params)
    if decision["decision"] != "deny":
        decision = model_override_decision(spawner_type, requested_type, model, params)
    if decision["decision"] != "deny":
        decision = brief_decision(requested_type, prompt, params)
    if decision["decision"] == "deny" and reason:
        return {"decision": "override", "reason": reason}
    return decision


# ---------------------------------------------------------------------------
# Model overrides: an agent's model comes from its definition.
# ---------------------------------------------------------------------------

_MODEL_REASON = (
    "Repeat the Agent call without the `model` parameter. The model of `{requested}` "
    "is set by its agent definition; agent `{spawner}` "
    "does not choose it, so passing `model` here only makes the work dearer than the "
    "type was designed to be. Exceptions are listed per (spawner, requested) pair in "
    "~/.claude/tools/orchestrate-params.json (`model_override_rights`)."
)


def model_override_decision(
    spawner_type, requested_type, requested_model, params=None
):
    """Decide whether a spawning agent may override the spawned agent's model.

    The main session (empty ``spawner_type``) decides models freely, and a call
    that passes no ``model`` at all takes the model from the agent definition
    and is always allowed. Any other override needs the exact
    ``(spawner, requested, model)`` triple in ``model_override_rights``.
    """
    model = (requested_model or "").strip()
    if not model:
        return {"decision": "allow"}
    spawner = agent_type_name(spawner_type)
    if not spawner:
        return {"decision": "allow"}

    p = _merged_params(params)
    requested = agent_type_name(requested_type)
    allowed = ((p.get("model_override_rights") or {}).get(spawner) or {}).get(
        requested
    ) or []
    if model.lower() in [str(a).strip().lower() for a in allowed]:
        return {"decision": "allow"}
    return {
        "decision": "deny",
        "reason": _MODEL_REASON.format(spawner=agent_ref(spawner), requested=agent_ref(requested)),
    }


# ---------------------------------------------------------------------------
# Offline experiment: a session may be declared offline, and then no command of
# that session may write beyond this machine or touch a deployment control
# plane at all.
# ---------------------------------------------------------------------------

_OFFLINE_REASON = (
    "offline experiment session: this command can reach production or a remote "
    "control plane; run the local equivalent or report the item as not provable "
    "offline."
)

# Flags that make an HTTP call a write rather than a read.
_HTTP_BODY_FLAGS = frozenset(
    {"-d", "-F", "--form", "-T", "--upload-file", "--post-file", "--post-data",
     "--body-data", "--body-file"}
)
_HTTP_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_HTTP_METHOD_FLAGS = ("-X", "--request", "--method")
_SUDO = frozenset({"sudo", "doas"})
_INNER_SHELLS = frozenset({"bash", "sh", "zsh", "ksh"})


def _offline_tokens(segment):
    """Tokens of one segment with wrappers (`rtk`, `rtk proxy`, `env`),
    environment assignments and `sudo` removed, so ``tokens[0]`` is the program
    that would actually run."""
    tokens = _tokens_after_keywords(segment)
    for _ in range(4):
        if not tokens:
            return tokens
        first = tokens[0]
        if _ENV_ASSIGN.match(first) or os.path.basename(first) in _SUDO:
            tokens = tokens[1:]
            if os.path.basename(first) in _SUDO:
                while tokens and tokens[0].startswith("-"):
                    tokens = tokens[1:]
            tokens = _unwrap(tokens)
            continue
        return tokens
    return tokens


def _positional(args):
    """Arguments that are neither flags nor the value of a ``--flag value``."""
    return [a for a in args if not a.startswith("-")]


def _host_of(text):
    """Host part of a URL, ``user@host:port`` or bare ``host:port``."""
    value = text.strip()
    if "://" in value:
        value = value.split("://", 1)[1]
    value = value.split("/", 1)[0].split("?", 1)[0]
    if "@" in value:
        value = value.rsplit("@", 1)[1]
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    if value.count(":") == 1:
        value = value.split(":", 1)[0]
    return value


def _is_local_host(host, local_hosts):
    host = (host or "").strip().lower()
    if not host:
        return True
    if host in local_hosts:
        return True
    # An unqualified name cannot be a public endpoint: a k8s service, a compose
    # service or a /etc/hosts alias all resolve inside this machine's world.
    return "." not in host and ":" not in host


def _flag_values(args, flags):
    """Values given to ``flags`` in either ``-h value`` or ``--host=value`` form."""
    out = []
    i = 0
    while i < len(args):
        arg = args[i]
        name, _, inline = arg.partition("=")
        if name in flags:
            if inline:
                out.append(inline)
            elif i + 1 < len(args):
                out.append(args[i + 1])
                i += 1
        i += 1
    return out


def _remote_endpoint(args, host_flags, local_hosts):
    """True when an argument names a host that is not on this machine."""
    candidates = list(_flag_values(args, host_flags))
    candidates += [a for a in args if "://" in a]
    for candidate in candidates:
        if not _is_local_host(_host_of(candidate), local_hosts):
            return True
    return False


def _http_is_write(args):
    for i, arg in enumerate(args):
        name, _, inline = arg.partition("=")
        if name in _HTTP_METHOD_FLAGS:
            value = inline or (args[i + 1] if i + 1 < len(args) else "")
            if value.strip().upper() in _HTTP_WRITE_METHODS:
                return True
            continue
        if arg.startswith("-X") and len(arg) > 2:
            if arg[2:].strip().upper() in _HTTP_WRITE_METHODS:
                return True
            continue
        if name in _HTTP_BODY_FLAGS or name.startswith("--data"):
            return True
        # httpie takes the method as a positional word.
        if not arg.startswith("-") and arg.upper() in _HTTP_WRITE_METHODS:
            return True
    return False


def _http_remote(args, local_hosts):
    for arg in args:
        if arg.startswith("-"):
            continue
        if "://" not in arg and "." not in arg and ":" not in arg:
            continue
        host = _host_of(arg)
        if host and not _is_local_host(host, local_hosts):
            return True
    return False


def _gh_denied(args, allowed, write_flags):
    positional = _positional(args)
    if not positional:
        return False
    if positional[0] == "api":
        return any(a.partition("=")[0] in write_flags for a in args)
    return " ".join(positional[:2]) not in allowed


def _offline_segment_denied(tokens, off):
    prog = _program(tokens)
    if not prog:
        return False
    args = tokens[1:]
    local_hosts = frozenset(
        str(h).strip().lower() for h in (off.get("local_hosts") or [])
    )

    if prog in set(off.get("denied_heads") or []):
        return True

    rule = (off.get("denied_subcommands") or {}).get(prog)
    if rule is not None:
        if prog == "gh":
            allowed = set((rule or {}).get("allow_only") or [])
            if _gh_denied(args, allowed, set(off.get("gh_api_write_flags") or [])):
                return True
        else:
            positional = _positional(args)
            if positional and positional[0] in set(rule or []):
                return True

    if prog in set(off.get("db_clients") or []):
        if _remote_endpoint(args, set(off.get("db_host_flags") or []), local_hosts):
            return True

    if prog in set(off.get("http_clients") or []):
        if _http_is_write(args) and _http_remote(args, local_hosts):
            return True

    return False


def _inner_shell_commands(command):
    """Command strings passed to ``bash -c '...'`` and friends, so that a gate
    on command heads is not defeated by one level of quoting."""
    import shlex

    try:
        tokens = shlex.split(command)
    except ValueError:
        return []
    out = []
    for i, token in enumerate(tokens):
        if os.path.basename(token) not in _INNER_SHELLS:
            continue
        for j in range(i + 1, len(tokens)):
            if tokens[j] in ("-c", "-lc", "-cl"):
                if j + 1 < len(tokens):
                    out.append(tokens[j + 1])
                break
            if not tokens[j].startswith("-"):
                break
    return out


def offline_decision(command, params=None, _depth=0):
    """Refuse a Bash command that can write beyond this machine or reach a
    deployment control plane at all.

    The property, not a repository's list: control-plane and remote-shell
    programs are refused outright; a version-control/registry/API client is
    refused for its writing subcommands; a database, broker or HTTP client is
    refused only when it is pointed at a host that is not this machine, and for
    HTTP only when the call carries a method or body that writes. Everything
    else - including any purely local command - is allowed.

    ``params`` supplies the parameters under its ``offline`` key; anything not
    given falls back to ``DEFAULT_PARAMS``.
    """
    text = (command or "").strip()
    if not text:
        return {"decision": "allow"}

    off = _merged_params(params).get("offline") or {}
    stripped = _strip_quotes(text)
    for segment in _segments(stripped):
        tokens = _offline_tokens(segment)
        if _offline_segment_denied(tokens, off):
            return {
                "decision": "deny",
                "reason": _OFFLINE_REASON,
                "head": _program(tokens),
            }

    if _depth == 0:
        for inner in _inner_shell_commands(text):
            nested = offline_decision(inner, params, _depth + 1)
            if nested["decision"] == "deny":
                return nested

    return {"decision": "allow"}


# --- Bash output clamp -------------------------------------------------------

_CLAMP_BYPASS = re.compile(r"(^|[\s/;&|(])(handoff\.sh|wait-for)(?=$|[\s;&|)])")
_ALREADY_CLAMPED = re.compile(r"\bclamp\.py\b")


def bash_clamp_decision(agent_type, command, params, out_path, tools_dir):
    """None to leave the command alone, else the command wrapped so its output
    lands in ``out_path`` and only a clamped view is printed. A ``{ }`` group
    keeps the persistent shell's state; the exit status is returned last."""
    cfg = (params or {}).get("bash_clamp") or {}
    if agent_type_name(agent_type) not in (cfg.get("types") or []):
        return None
    if _CLAMP_BYPASS.search(command) or _ALREADY_CLAMPED.search(command):
        return None
    out = shlex.quote(out_path)
    clamp = shlex.quote(os.path.join(tools_dir, "clamp.py"))
    return (
        "{ %s\n} > %s 2>&1; __orch_rc=$?; /usr/bin/python3 %s %s --head %d --tail %d --max-bytes %d; ( exit $__orch_rc )"
        % (command, out, clamp, out, cfg["head_lines"], cfg["tail_lines"], cfg["max_bytes"])
    )


_OWN_TRANSCRIPT_RE = re.compile(r"/subagents/agent-[^/]+\.jsonl$")


def own_transcript_path(transcript, agent_id):
    """A subagent hook gets either its own transcript, or the parent's plus an
    ``agent_id``. Return the subagent's own transcript path, or "" when neither
    shape applies (the parent session itself)."""
    if not transcript:
        return ""
    if _OWN_TRANSCRIPT_RE.search(transcript):
        return transcript
    if not agent_id:
        return ""
    base = transcript[: -len(".jsonl")] if transcript.endswith(".jsonl") else transcript
    return os.path.join(base, "subagents", "agent-%s.jsonl" % agent_id)


# ---------------------------------------------------------------------------
# Retro 2026-10-12, round 2: four decisions at the point where a loaded rule
# was not applied. Evidence: ~/.claude/retro/findings/ (833 mistakes, 25
# sessions); the class table is in ~/.claude/retro/CLASSES.md.
# ---------------------------------------------------------------------------

# -- merge gate: a change reaches a shared path only with a real-path check --

CHECK_RAN_TOKEN = "CHECK_RAN:"
PROD_POSITION_TOKEN = "PROD_POSITION:"
WAY_BACK_TOKEN = "WAY_BACK:"
WORSE_FOR_TOKEN = "WORSE_FOR:"
# The phrase anywhere in the command: the field check for every caller.
_MERGE_RE = re.compile(
    r"\bgh\s+pr\s+merge\b"
    # git global options may stand between `git` and `push` (`git -C <dir> push`).
    r"|\bgit(?:\s+(?:-C|-c|--git-dir|--work-tree|--namespace)(?:=|\s+)\S+|\s+-\S+)*"
    r"\s+push\b[^|;&\n]*\b(?:master|main)\b"
)
# The stricter test for refusing a delegate as a delegate (CASE-62): the landing
# at command position (line start, a separator, `then`/`do`/`else`, a case arm,
# a brace group) behind env assignments and the rtk, time, env, exec and nohup
# wrappers. Only heredoc bodies are stripped, so a grep pattern or a heredoc that
# holds the phrase is not a landing; a delegate whose command only holds the
# phrase falls through to the field check above.
_LANDING_RE = re.compile(
    r"(?:^|[;&|(){\n]|\b(?:then|do|else)\b)\s*"
    r"(?:(?:\w+=(?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|\S*)|rtk(?:\s+proxy)?|time(?:\s+-p)?|env(?:\s+-\S+)*"
    r"|exec|nohup|command|sudo(?:\s+-\S+)*|nice(?:\s+-n\s+\S+|\s+-\S+)*|timeout(?:\s+-\S+)*\s+\S+)\s+)*"
    # An absolute or relative program path counts (`/usr/bin/git`, `/opt/homebrew/bin/gh`).
    r"(?:[^\s;&|(){}]*/)?(?:gh\b[^;&|\n]*\bpr\s+merge\b"
    r"|git(?:\s+(?:-C|-c|--git-dir|--work-tree|--namespace)(?:=|\s+)\S+|\s+-\S+)*"
    r"\s+push\b[^|;&\n]*(?:(?<![\w/.-])|(?<=refs/heads/))(?:master|main)(?![\w-]))"
)
_LANDING_HEREDOC_RE = re.compile(r"(<<-?[ \t]*(['\"]?)(\w+)\2[^\n]*\n).*?^[ \t]*\3[ \t]*$", re.S | re.M)
_SHELL_C_RE = re.compile(r"\b(?:ba|z)?sh\s+(?:-\w+\s+)*-\w*c\w*\s+(\"(?:[^\"\\]|\\.)*\"|'[^']*')")


def is_landing(command):
    """True when ``command`` runs ``gh pr merge`` or a push to master/main at
    command position, inside a ``bash -c``/``sh -c`` body included."""
    text = _LANDING_HEREDOC_RE.sub(r"\1", command or "")
    if _LANDING_RE.search(text):
        return True
    for m in _SHELL_C_RE.finditer(text):
        body = m.group(1)[1:-1]
        if m.group(1)[0] == '"':
            body = re.sub(r"\\(.)", r"\1", body, flags=re.S)
        if is_landing(body):
            return True
    return False


_MERGE_REASON = (
    "Refused by merge-gate: this command lands a change on a shared branch. Run "
    "the declared check on the real path first (service start plus one unit "
    "through natively, against the shared local store container or a production "
    "read route, never a container per task; on a numeric path the target before and after), then repeat the "
    "command with the fields below: a change lands only with the check, its "
    "production position, the way back and who gets worse. Unit tests or a review "
    "alone do not count (retro 2026-10-12: 36 merges without a real-path check "
    "cost 57 h and one irreversible mass send)."
)
_MERGE_FIELD_DOCS = (
    (CHECK_RAN_TOKEN, "`CHECK_RAN: <what ran, result>`"),
    (PROD_POSITION_TOKEN, "`PROD_POSITION: <dimension along which blast radius grows, production's number on it, source>`"),
    (WAY_BACK_TOKEN, "`WAY_BACK: <means of undo, minutes>`"),
    (WORSE_FOR_TOKEN, "`WORSE_FOR: <who gets worse or can break for every consumer after this change, the new bottleneck; or none, with the reason>`"),
)


# Rules files loaded into every session; growing them costs every session.
ALWAYS_ON_PATHS = frozenset(("rules/always-on.md", "rules/always-on-claude.md"))
_ALWAYS_ON_RE = re.compile(r"ALWAYS_ON:\s*(\d+)\s*->\s*(\d+)\s*chars")
_REMOVED_RE = re.compile(r"\bremoved:\s*(?:'([^']*)'|\"([^\"]*)\"|([^;\n'\"]*))")
_GROW_REASON_RE = re.compile(r"\breason:\s*[^\s;'\"]")
_ALWAYS_ON_LEAD = (
    "Refused by merge-gate: this push changes an always-on rules file, whose "
    "size every session pays for."
)
_ALWAYS_ON_DOC = (
    "`ALWAYS_ON: <before> -> <after> chars` (wc -c of the file) and, when it "
    "grows, `removed: <text cut elsewhere>` or `reason: <why the always-on "
    "layer must grow>` (retro CASE-19: an on-demand placement of the measured "
    "budget rule was read by no fresh agent, live 0/3, against 0/3 -> 3/3 when "
    "loaded)"
)


def _always_on_satisfied(cmd, changed_paths):
    """True unless ``changed_paths`` touch an always-on rules file and the
    command lacks the size change, or what was removed / why it grows.
    ``changed_paths`` None means unknown: no requirement."""
    if not changed_paths or not ALWAYS_ON_PATHS.intersection(changed_paths):
        return True
    size = _ALWAYS_ON_RE.search(cmd)
    if not size:
        return False
    if int(size.group(2)) <= int(size.group(1)) or _GROW_REASON_RE.search(cmd):
        return True
    removed = _REMOVED_RE.search(cmd)
    text = removed and "".join(g or "" for g in removed.groups()).strip()
    return bool(text) and text.lower() != "none"


_DELEGATE_LANDING_REASON = (
    "Refused by merge-gate: a delegate never lands a change on a shared branch, "
    "whatever its prompt says (CASE-62). Commit on the task branch, reply with "
    "`commits:` and the check, and name the landing request under `deviations:`; "
    "the main session lands after the reviews (orchestrate step 8, Land)."
)


def is_delegate(payload):
    """True when a hook payload comes from a subagent: its own transcript is a
    subagents/agent-*.jsonl file, or the payload names an ``agent_id``. A main
    session started with ``claude --agent`` carries ``agent_type`` too, so the
    type alone does not tell (probe 2026-11-04, CASE-62)."""
    # A non-empty sentinel stands in for a missing transcript so that agent_id alone counts.
    return bool(own_transcript_path(payload.get("transcript_path") or "-", payload.get("agent_id") or ""))


def merge_gate_decision(command, changed_paths=None, delegate=False, ci=None):
    """Deny a delegate's landing (``is_landing``) always. Any other command that
    holds ``gh pr merge`` or a push to master/main, from any caller, is denied
    unless it carries ``CHECK_RAN:``, ``PROD_POSITION:``, ``WAY_BACK:`` and
    ``WORSE_FOR:``, ``ALWAYS_ON:`` when ``changed_paths`` touch an always-on
    rules file, and ``# CI_FIX: <sha7> ...`` when ``ci`` (``ci_tip_state``
    of the target branch) is red. An unknown ``ci`` passes open; its cause is
    named when the command is refused for another reason."""
    cmd = command or ""
    if delegate and is_landing(cmd):
        return {"decision": "deny", "kind": "delegate", "reason": _DELEGATE_LANDING_REASON}
    if not _MERGE_RE.search(cmd):
        return {"decision": "allow"}
    missing = [doc for token, doc in _MERGE_FIELD_DOCS if token not in cmd]
    lead = _MERGE_REASON if missing else _ALWAYS_ON_LEAD
    if not _always_on_satisfied(cmd, changed_paths):
        missing.append(_ALWAYS_ON_DOC)
    ci = ci or {"state": "unread"}
    red = ci["state"] == "red" and not _ci_fix_lifts(cmd, ci["sha"])
    if red:
        if not missing:
            lead = _CI_RED_LEAD
        missing.append(_ci_red_doc(ci))
    if not missing:
        return {"decision": "allow"}
    reason = lead + " Missing: " + "; ".join(missing) + "."
    if ci["state"] == "unknown":
        reason += " Workflow state unknown: %s." % ci["cause"]
    return {"decision": "deny", "reason": reason}


_CI_RED_LEAD = (
    "Refused by merge-gate: a completed workflow run (CI or publish) of the tip "
    "sha of the target branch is red; a landing on a red tip hides its own "
    "breakage behind the earlier one (25 red runs on agents-personal-skills "
    "master from 2026-10-31, 7 landings pushed on it without reading the state)."
)
_CI_RED_CONCLUSIONS = frozenset(("failure", "timed_out", "action_required", "startup_failure"))
_CI_GREEN_CONCLUSIONS = frozenset(("success", "skipped", "neutral"))
_CI_IGNORED_EVENTS = frozenset(("schedule", "workflow_dispatch"))


def ci_tip_state(runs):
    """Workflow verdict of the branch tip from ``gh run list --event push
    --json status,conclusion,databaseId,headSha,event,workflowName`` (newest
    first), or None when the read failed. Scheduled and manual runs are
    dropped; the tip is the newest sha with a completed run. Red when a
    completed run of the tip is red; green when every run of the tip is
    completed green; otherwise (a run still in progress, cancelled, stale)
    unknown. Returns ``{"state": "red", "sha", "runs"}`` (the red runs),
    ``{"state": "green", "sha"}`` or ``{"state": "unknown", "cause"}``."""
    if runs is None:
        return {"state": "unknown", "cause": "gh read failed"}
    runs = [r for r in runs if r.get("event") not in _CI_IGNORED_EVENTS]
    sha = next((r.get("headSha") for r in runs if r.get("status") == "completed"), None)
    if not sha:
        return {"state": "unknown", "cause": "no completed push run in the last %d runs" % len(runs)}
    tip = [r for r in runs if r.get("headSha") == sha]
    bad = [r for r in tip if r.get("status") == "completed" and r.get("conclusion") in _CI_RED_CONCLUSIONS]
    if bad:
        return {"state": "red", "sha": sha, "runs": bad}
    if all(r.get("status") == "completed" and r.get("conclusion") in _CI_GREEN_CONCLUSIONS for r in tip):
        return {"state": "green", "sha": sha}
    return {"state": "unknown", "cause": "tip %s has no verdict (%s)" % (
        sha[:7], ", ".join(sorted({str(r.get("conclusion") or r.get("status")) for r in tip})))}


def _ci_fix_lifts(cmd, sha):
    reason = override_marker(cmd, "CI_FIX")
    token = (reason or "").split()[0].lower() if reason else ""
    return len(token) >= 7 and sha.lower().startswith(token)


def _ci_red_doc(ci):
    runs = ", ".join("%s run %s %s" % (r.get("workflowName") or "workflow", r.get("databaseId"), r.get("conclusion"))
                     for r in ci["runs"])
    sha7 = ci["sha"][:7]
    return ("a green target branch: tip %s is red (%s); fix it in this push and add the line "
            "`# CI_FIX: %s <what the push repairs>`, or, for a red run this push cannot repair "
            "(an external publish failure), `# CI_FIX: %s publish red: <cause>, not this push`"
            % (sha7, runs, sha7, sha7))


# `gh pr merge` options that take a separate value.
_PR_MERGE_VALUE_OPTIONS = frozenset({
    "-b", "--body", "-F", "--body-file", "-t", "--subject", "-R", "--repo",
    "-A", "--author-email", "--match-head-commit",
})


def landing_target(command, cwd):
    """``{"dir", "branch", "pr"}`` of the first landing in ``command``: the
    repository directory (``cwd`` moved by a literal ``cd``/``pushd``/``git
    -C``; None when a move is not literal or ``cwd`` is None), the branch a
    push names (None for ``gh pr merge``) and the PR number it names."""
    hit = _landing_walk(command, cwd)
    if hit is None:
        return {"dir": None, "branch": None, "pr": None}
    return {"dir": hit["dir"], "branch": hit.get("target"), "pr": hit.get("pr")}


# git push options that take a separate value.
_PUSH_VALUE_OPTIONS = frozenset({"--repo", "-o", "--push-option", "--receive-pack", "--exec"})


def push_range(command, cwd):
    """``{"dir", "remote", "src", "target"}`` of the first ``git push`` in
    ``command`` that updates master or main, or None when the repository
    directory, remote or refspec is not literal. ``cwd`` is the directory the
    command starts in; a literal ``cd``, ``pushd`` and ``git -C`` move it."""
    hit = _landing_walk(command, cwd)
    if hit is None or "remote" not in hit or not hit["dir"]:
        return None
    return {k: hit[k] for k in ("dir", "remote", "src", "target")}


def _landing_walk(command, cwd):
    """The first push to master/main or ``gh pr merge`` in ``command`` with
    the directory it runs in (None when not literal)."""
    directory = cwd or None
    for tokens in _shell_segments(command or ""):
        tokens = _tokens_after_keywords(" ".join(tokens))
        prog = _program(tokens)
        if prog in ("cd", "pushd"):
            directory = _cd_target(prog, tokens[1:], {"dir": directory}) if directory else None
            continue
        if prog == "gh" and tokens[1:3] == ["pr", "merge"]:
            rest, pr, j = tokens[3:], None, 0
            while j < len(rest):
                if rest[j].startswith("-"):
                    j += 2 if rest[j] in _PR_MERGE_VALUE_OPTIONS else 1
                    continue
                pr = pr or (rest[j] if rest[j].isdigit() else None)
                j += 1
            return {"dir": directory, "pr": pr}
        if prog != "git":
            continue
        args, repo, i = tokens[1:], directory, 0
        while i < len(args) and args[i].startswith("-"):
            if args[i] == "-C" and i + 1 < len(args):
                repo = _resolve(args[i + 1], {"dir": repo}) if repo or args[i + 1].startswith("/") else None
            i += 2 if args[i] in _GIT_VALUE_OPTIONS else 1
        if i >= len(args) or args[i] != "push":
            continue
        operands, rest = [], args[i + 1:]
        j = 0
        while j < len(rest):
            if rest[j].startswith("-"):
                j += 2 if rest[j] in _PUSH_VALUE_OPTIONS else 1
                continue
            operands.append(rest[j])
            j += 1
        for spec in operands[1:]:
            src, _, dst = spec.lstrip("+").rpartition(":")
            dst = dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
            if dst in ("master", "main"):
                return {"dir": repo, "remote": operands[0], "src": src or "HEAD", "target": dst}
    return None


# -- reply lint: a final reply carries its observation and stays in authority --

_DONE_RE = re.compile(
    r"(?<![\w-])(?:готов[оаы]?|сделан[оаы]?|исправлен[оаы]?|починен[оаы]?|починил[аи]?"
    r"|закрыт[оаы]?|влит[оаы]?|done|fixed|resolved)(?![\w-])",
    re.IGNORECASE,
)
_NEGATED_DONE_RE = re.compile(
    r"(?:\bне\b|\bещё не\b|\beще не\b|\bnot\b|\bisn'?t\b|\bno longer\b)\s+\S*\s*$",
    re.IGNORECASE,
)
_OBSERVATION_RE = re.compile(
    r"```"
    r"|measured|observed|assumed|замер|наблюда|измер|не\s+(?:пере)?провер|не\s+повторял|не\s+воспроизводил[аи]?\b|по\s+словам|со\s+слов\b|not verified|unverified"
    r"|\b(?:delegate|builder|subagent|agent|reviewer)['’]s\s+claim\b"
    r"|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}(?::\d{2})?Z?\b"
    r"|\b\d+(?:[.,]\d+)?\s?(?:ms|мс|s|с|sec|сек|min|мин|h|ч|%|/s|/с|[KMG]i?B|[КМГ]Б|rows|строк|LOC|cores?)\b"
    r"|(?<![\w-])(?=[0-9a-f]*\d)[0-9a-f]{7,40}(?![\w-])|(?<![\w-])[A-Za-z][\w-]*\s+#\d+\b"
    r"|\bexit\s+\d+|\b\d+\s*(?:/|из|of)\s*\d+\s+(?:тест\w*|tests?)\b"
    r"|\b\d+\s+(?:тест\w*|tests?)\s+(?:прош\w*|pass\w*)"
    r"|\b\d+/\d+\s*(?:→|->)\s*\d+/\d+",
    re.IGNORECASE,
)
# A first-person commitment to do work later: a perfective 1st-person future
# verb of work, a deferral phrase, or "I'll <work verb>". Only a judge prefilter:
# the judge decides whether the commitment is an unbacked deferral.
_PROMISE_RE = re.compile(
    r"\b(?:поправлю|исправлю|сделаю|добавлю|заведу|открою|починю|допишу|проверю"
    r"|вернусь\s+к|займусь|доделаю|перепишу)\b"
    r"|(?:отдельн\w+|следующ\w+)\s+(?:PR|пулл?-?реквест\w*|коммит\w*)"
    r"|\bI(?:'ll|\s+will)\s+(?:fix|open|add|do|follow\s+up|look|update|write|check)\b"
    r"|\b(?:in\s+a\s+)?follow-?up\s+PR\b|\bseparately\s+later\b",
    re.IGNORECASE,
)
# Work offered on the owner's consent or command ("если подходит", "по твоей
# команде", "if that works for you"). A condition on the agent's own result
# ("если нормально отработает", "if it works") names no owner and is not one.
# Part of the judge prefilter: such an offer goes to the judge.
_OWNER_CONSENT = (
    r"\bесли\s+(?:\w+\s+)?(?:подход\w*|соглас\w*|хоти\w*|хочешь|устраива\w*|одобр\w*)\b"
    r"|\bесли\s+(?:тебе|вам)\s+(?:ок|окей|норм\w*)\b"
    r"|\bпо\s+(?:твоей|вашей)\s+команде|скажи(?:те)?\s*[\u2014\u2013-]+\s*сделаю|\bon\s+your\s+go\b"
    r"|\bif\s+(?:that|this|it)\s+(?:works|is\s+(?:ok|fine))\s+(?:for|with|to)\s+you\b"
    r"|\bif\s+(?:that|this)\s+sounds\s+(?:good|right|fine|ok)\b"
    r"|\bif\s+you\s+(?:agree|want|approve|prefer)\b"
)
REPLY_LINT_MARKER = "reply-lint:"
_CLAIM_REASON = (
    REPLY_LINT_MARKER + " the reply claims completion without its observation. Attach "
    "the observation that proves it (command or query, value, time) labelled "
    "measured / observed, on one sampled real artifact of the original scenario; a "
    "raw read (rows or command output, not a number computed from them) made by a "
    "delegate or earlier in this session is cited with its provenance "
    "(who or which command, value, time); or withdraw the completion claim and state what is not known and what "
    "blocks its read. A number from the owner, a client, memory or "
    "a delegate is a claim until reproduced from the primary source. Append only the missing part; do not "
    "repeat the reply."
)
_DEFERRAL_REASON = (
    REPLY_LINT_MARKER + " the reply defers work it could do this turn (\"{sentence}\"). "
    "Do it now if it is inside your authority. A step that waits on something that is not you names what it "
    "waits on and the watch armed on it; a note or file written this turn to hold the step is not tracking. "
    "Append only the missing part; do not repeat the reply."
)
_NEXT_STEP_REASON = (
    REPLY_LINT_MARKER + " the reply ends on a step of your own that nothing waits for (\"{sentence}\"). "
    "Run it now, in this turn. A step that waits on something that is not you names what it waits on and "
    "the watch armed on it (Monitor id, Cron id, agent, PR check, the owner's instruction to stop). A file or "
    "note written this turn is not tracking."
)

_TIMED_STEP_REASON = (
    REPLY_LINT_MARKER + " the reply names a step of your own at a time that has not arrived (\"{sentence}\") "
    "and nothing wakes the session on a clock for it (no Cron job, no pending /loop wakeup). Arm one `CronCreate` one-shot at that time now and name "
    "its id, its fire time, that `CronList` shows it and that session exit kills it; or state that nothing of "
    "yours runs before the owner's word at that time. Append only the missing part; do not repeat the reply."
)

# Starts a deferral-family return of a later stop; the next later stop of the turn finds it (``later_deferral_open``).
LATER_DEFERRAL_MARKER = REPLY_LINT_MARKER + " (later stop)"

# Starts the stop-reason return; a later stop of the same turn finds it (``stop_reason_answer_open``).
STOP_REASON_MARKER = REPLY_LINT_MARKER + " (stop-reason)"
_STOP_REASON_REASON = (
    STOP_REASON_MARKER + " nothing of this session is live (no background task, Monitor, agent, scheduled job or "
    "pending wakeup) and the reply has no section headed `Why work stopped`. If work you can do now remains, do "
    "it now: this return does not end the turn. Only when the turn truly ends, close the reply with a last block: "
    "a line holding only the heading `Why work stopped` (in a Russian chat `Почему работа остановлена`; any other "
    "language uses the English form), then the reason, of one kind: the task is done, with its observation (for a "
    "plain answer: the question is answered and no work of yours remains, one line); the owner's answer or action, "
    "named in full (a question through AskUserQuestion; a blocker with the quoted error of the failed attempt or "
    "the owner's action that clears it); the owner said to stop; or the task is done and a remaining step waits on "
    "an event or a date this session cannot hold, with the durable record that tracks it named (an issue or a "
    "committed file). A remaining step with no such record is work left for later, not a reason. Append "
    "only the missing part; do not repeat the reply."
)

_PROVEN_FORM = "`Proven: <cause> — <command or query>, <time> → <quoted fragment>; explains <X> of <Y>`"
# Starts every first-cause reason; a later stop of the same turn finds it in the transcript (``first_cause_open``).
FIRST_CAUSE_MARKER = REPLY_LINT_MARKER + " (first-cause)"
# Lets a return that asks for the whole reply again stand beside returns that ask for an addendum only.
_OVERRIDES_ADDENDUM = (
    "this overrides \"do not repeat the reply\" and \"append "
    "only the missing part\" in any other part of this return."
)
_FIRST_LINE_NEXT = (
    "The last message you send in this turn is the whole reply again, opening with that corrected first "
    "paragraph; " + _OVERRIDES_ADDENDUM
)
_FIRST_CAUSE_REASON = (
    FIRST_CAUSE_MARKER + " the first paragraph of the reply says what held, caused or broke something, and a cause "
    "opens a message only under " + _PROVEN_FORM + ". Keep in the opening only the effect a read showed, as "
    "`Fact:`, and move the cause below the first paragraph as a labelled hypothesis with the read that decides it; "
    "run that read now when it is within reach. Open with `Unknown: <the read that decides it> — blocked by <...>` "
    "only when that read is blocked, and name the effect there, never a cause. Open with `Proven:` only when a read "
    "that rules out the other causes has already run: a change followed by the effect is not that read, and the "
    "same sentence under a new label is not a correction. If the paragraph names no cause (an event, a setting, an "
    "action of your own), restate it without the cause wording; a line saying it names no cause does not clear "
    "this return. " + _FIRST_LINE_NEXT
)
_PROVEN_FORM_REASON = (
    FIRST_CAUSE_MARKER + " the `Proven:` first line lacks its full form " + _PROVEN_FORM + ": the cause, a spaced "
    "dash, the command or query, the time as HH:MM, an arrow, the fragment quoted (backticks, «» or quotes), and X "
    "and Y as counts with X from 1 to Y. Complete it only from a read, already run, that rules out the other causes. "
    "Without such a read the cause leaves the opening: open with `Fact:` stating the effect alone, or with "
    "`Unknown: <the read that decides it> — blocked by <...>` when that read is blocked, and put the cause below the "
    "first paragraph as a labelled hypothesis with the read that decides it. " + _FIRST_LINE_NEXT
)
# Asked of every `Proven:` opening before its form: one requirement chain per return.
_UNREAD_REASON = (
    FIRST_CAUSE_MARKER + " a `Proven:` line turns a hypothesis into the fact the next decision rests on, so before it "
    "stands the reply carries a line `Unread:` that lists every record you have not read which could change this "
    "cause or the shape of the work built on it: what is already known about this object, in our own records and "
    "outside them, and the layer below the one where you saw the effect; each with the one read that covers it. Run "
    "now every such read that costs less than the work this cause would start, and write the first line from what "
    "they return. When nothing is left unread, the line is exactly `Unread: none` (in the reply's language «нет»), "
    "with the reads that covered each record listed below it. With a listed read still not run, the cause leaves the opening: open with `Fact:` stating the effect alone, or with "
    "`Unknown: <the read that decides it> — blocked by <...>`, and put the cause below the first paragraph as a "
    "labelled hypothesis. " + _FIRST_LINE_NEXT
)
_UNKNOWN_WHY_REASON = (
    FIRST_CAUSE_MARKER + " an `Unknown:` line names the read that decides and what blocks it; a why-question "
    "carries its own premise; the observed effect goes as numbers, without a why-clause. " + _FIRST_LINE_NEXT
)

_LEVER_REASON = (
    REPLY_LINT_MARKER + " a lever that makes a step faster is listed before the read of who consumes that "
    "step's result; name the consumer (from its own code or manifest) and whether the step is needed, or list "
    "that read as the first step; work with no consumer is removed, and its removal is the lever; a stage or "
    "wait whose cause you call unknown gets no lever until its mechanism is read (a log line, an interval, a flag)."
)

# -- lever trigger: a lever that speeds up an existing step, with no read of who consumes it --

LEVER_CHARS = 600
_LEVER_WORD_RE = re.compile(r"рычаг|\blevers?\b(?!\s*#\d)", re.IGNORECASE)
_LEVER_RE = re.compile(
    r"флаг|flag|requeue|интервал|interval|параллел|parallel|слить|сплющ|merge|flatten|ускор|быстрее"
    r"|кэш|cache|таймаут|timeout|poll|(?<!в)опрос",
    re.IGNORECASE,
)
_LEVER_CONSUMER_RE = re.compile(
    r"кто\s+(?:читает|потребляет|использует|ждёт|ждет)|никто\s+не\s+(?:читает|потребляет|использует)"
    r"|никому\s+не\s+нуж\w{0,4}\s+(?:шаг|этап|результат)|потребител|нужн(?:а|о|ы|ен)?\s+ли"
    r"|зачем\s+(?:он|она|оно|они|нужн)|needed at all|who\s+(?:reads|uses|waits)"
    r"|removal\s+(?:of\s+the\s+)?(?:step|stage|job|link|edge|wait)|removal is the lever"
    r"|consumer\s+(?:of|is|reads|needs)|no\s+consumer|consumed\s+by|who\s+consumes|no one consumes"
    r"|убрать\s+(?:шаг|звено|связ)|убира(?:ем|ю)\s+(?:шаг|этап|звено|связ|джоб|job)"
    r"|лишн\w{0,12}\s+(?:шаг|этап|звен|связ|джоб|job)|(?:шаг|этап|стади)\w{0,12}\s+не\s+нуж"
    r"|(?:step|stage|job|link|edge)\s+(?:is\s+)?not\s+needed"
    r"|рычаг\w{0,4}\s+не\s+став|no\s+lever\s+(?:until|before)",
    re.IGNORECASE,
)


# A stage whose cause the reply itself leaves unexplained: a lever on it is a candidate with or
# without a speed-up form.
_LEVER_UNEXPLAINED_RE = re.compile(
    r"(?:причин|механизм)\w{0,4}(?:\s+\w+){0,2}\s+(?:не\s+найден|неизвестн|не\s+провер|не\s+выяснен)"
    r"|cause(?:\s+of(?:\s+\w+){1,3})?\s+(?:is\s+|was\s+|remains\s+)?(?:unknown|not\s+found|unverified|unexplained)"
    r"|не\s+удалось\s+(?:найти|объяснить)|unexplained",
    re.IGNORECASE,
)


def lever_candidate(reply):
    """The sentences carrying the lever word (at most ``LEVER_CHARS``) when the reply lists a lever
    with a speed-up form or on a stage it calls unexplained, and names no consumer or necessity
    read, else ""."""
    text = reply or ""
    if (not _LEVER_WORD_RE.search(text) or not (_LEVER_RE.search(text) or _LEVER_UNEXPLAINED_RE.search(text))
            or _LEVER_CONSUMER_RE.search(text)):
        return ""
    return _matching_sentences(text, _SENTENCE_BREAK_RE, _LEVER_WORD_RE, LEVER_CHARS)


def _matching_sentences(text, split_re, match_re, cap, tail=False):
    """The sentences of ``text`` (split by ``split_re``) that ``match_re`` finds, joined with whitespace squeezed and
    cut to ``cap`` chars: the first ``cap``, or with ``tail`` the last."""
    joined = re.sub(r"\s+", " ", " ".join(s.strip() for s in split_re.split(text) if match_re.search(s)))
    return joined[-cap:] if tail else joined[:cap]


# -- duration: a work estimate in days or weeks with no builder-run basis next to it (CASE-63, CASE-88) --

# One body for both entries; {subject} names what is returned (the reply, or the AskUserQuestion dialog).
_DURATION_BODY = (
    " (duration) the {subject} gives a duration for the agent's own or a delegate's work in days or "
    "weeks. Derive it from measured runs: the minutes one recent builder run took for a comparable part, its review "
    "and fix rounds, CI minutes and rollout minutes; `~/.claude/tools/pace <repository>` prints the measured minutes "
    "from the first builder event to the merge (median). Parts that do not depend on each other are "
    "built at the same time, so the duration is the longest chain of dependent parts, not the sum of all parts. The lines or commits a "
    "repository received per calendar day measure how much work was asked for, not how fast it is done, and are not "
    "a pace. State the result in hours with these numbers next to it; days appear only for a named wait on "
    "something that is not the agent. Open the correction with the re-derived hours and the runs they come from; "
    "withdraw the old number after that in one sentence that does not say why it was wrong, since a cause in the "
    "first paragraph is returned again by `first-cause`."
)
_DURATION_REASON = REPLY_LINT_MARKER + _DURATION_BODY.format(subject="reply")
_ASK_DURATION_REASON = "Refused by ask-existing-gate" + _DURATION_BODY.format(subject="question")
DURATION_CHARS = 400
_DURATION_NUMBER = (
    r"(?:\d+(?:[.,]\d+)?(?:\s*[–—-]\s*\d+(?:[.,]\d+)?)?"
    r"|од(?:ин|на|ну|ного|ной|ним)|дв(?:а|е|ух|ое|умя)|тр(?:и|[её]х|ое|емя)|четыр\w*|пят\w*|шест\w*|сем[ьи]"
    r"|вос[еь]м\w*|девят\w*|десят\w*|пар[уыа]|нескольк\w*|полтор[аы]"
    r"|one|two|three|four|five|six|seven|eight|nine|ten|(?:a\s+)?few|several|(?:a\s+)?couple(?:\s+of)?)"
)
_DURATION_UNIT = r"(?:дн(?:я|ей|ям|ями)|день|сут(?:ок|ки)|недел\w*|days?|weeks?)"
# Broad on purpose: a number before or after a day or week unit, or a bare accusative week; the judge decides.
_DURATION_RE = re.compile(
    r"(?<![\w.,])(?:" + _DURATION_NUMBER + r"\s*(?:-\s*)?(?:(?:календарн|рабоч)\w*\s+|(?:working|calendar|business)\s+)?"
    + _DURATION_UNIT
    + r"|(?:дн(?:я|ей)|день|сут(?:ок|ки)|недел[июь])\s*[–—-]?\s*(?:\d+|дв[ае]|тр[иёе]\w*|четыр\w*|пят\w*)"
    + r"|недел(?:ю|ьку)|пол(?:дня|недели|суток)|(?<!per\s)(?<!once\s)(?<!times\s)a\s+(?:day|week))(?!\w)",
    re.IGNORECASE,
)
_DURATION_SENTENCE_RE = re.compile(r"[.!?](?=\s|$)|(?<!\d)[.!?](?!\d)|\n")


def duration_candidate(text):
    """The sentences of ``text`` that give a duration in days or weeks (``_DURATION_RE``, at most
    ``DURATION_CHARS``), else "": the cheap trigger of question F; whether it is a work estimate without a run
    basis is the judge's answer. Code and paths are blanked first."""
    return _matching_sentences(_blank_code_paths_quoted(text or ""), _DURATION_SENTENCE_RE, _DURATION_RE, DURATION_CHARS)


def ask_duration_candidate(tool_input):
    """``duration_candidate`` over every stem, option label and description of an AskUserQuestion input."""
    return duration_candidate("\n".join(_ask_texts(tool_input)))


def duration_return(candidate, verdict, reason=_DURATION_REASON):
    """The one decision of rule `duration` for both entries (a reply at its first stop, an AskUserQuestion
    input, whose caller passes ``_ASK_DURATION_REASON``): ``reason`` when the trigger matched and the judge
    ``verdict`` says the text gives a work duration in days or weeks with no run basis, else None (no verdict:
    fail open)."""
    if candidate and isinstance(verdict, dict) and verdict.get("duration") is True:
        return reason
    return None


_DURATION_QUESTION = (
    "QUESTION {label}, WORK DURATION WITHOUT A RUN BASIS. The text names days or weeks: \"{sentence}\". Answer "
    "true when it gives the owner a duration in days or weeks (a number, a range, a bound such as \"up to\" or "
    "\"more than\", or \"a week\") for work the agent itself or its delegates (builders, subagents, reviewers it "
    "runs) will do, and that duration is not derived, in the text, from measured run times: the minutes a recent "
    "builder run took for a comparable part, its review and fix rounds, CI minutes and rollout minutes. Not such "
    "a basis, so still true: a conversion to hours (\"2 weeks, that is about 80 hours\"), a CI or wait time "
    "next to the duration that it is not derived from (\"3 weeks; CI takes 12 minutes\"), a pace from lines or "
    "commits a day, a delegate's or a human's count of days. Answer false when the days or weeks are a wait on a "
    "named other party or on an event the agent does not do (a vendor, a colleague, a provider's approval, mailbox "
    "warmup, data accumulating), days counted as data rather than as time the work takes (the days of data a "
    "test, a job or a recompute covers or has left), a retention period, a measurement or data window, an age, a "
    "schedule or a recurrence, the length of work already done, the owner's or someone else's words quoted or reported, an "
    "estimate the text withdraws without giving it again in days or weeks, or a rule or an example. When unsure, "
    "answer false.\n\n"
)


# -- reach: a fact declared out of reach after one route failed, other routes untried (CASE-90) --

# Starts every reach return; a later stop counts it (``reach_open``) apart from first-cause.
REACH_MARKER = REPLY_LINT_MARKER + " (reach)"
_REACH_REASON = (
    REACH_MARKER + " the reply says a fact cannot be learned, or that only the owner can obtain or check it "
    "(\"{sentence}\"). What is out of reach is the fact, not one route to it: a read that failed is one route. List "
    "every other route to the same fact that you have not tried (another source of the same data, a search by the "
    "exact name the earlier reads printed, a measurement of the material already in hand) and run each of them now. "
    "The sentence stays in the reply only with the routes tried and the failure of each quoted; when a route "
    "answers, the reply is rewritten from what it returned. The last message you send in this turn is the whole "
    "reply again."
)
# Closes a joined return holding `reach` without `first-cause` (which carries the clause itself).
_REACH_JOINED_NEXT = "The whole reply again: " + _OVERRIDES_ADDENDUM
REACH_CHARS = 400
# The trigger is three parts in either order: a verb of learning a fact, a negated ability, an owner or access
# wording. Broad on purpose (any wording that a fact cannot be learned or that only the owner can get it); the judge
# decides.
_REACH_VERB = (r"(?:определить|узнать|установить|выяснить|проверить|получить|прочитать|достать|понять|найти"
               r"|подтвердить|увидеть|открыть|посмотреть|восстановить|воспроизвести|посчитать|подсчитать|измерить"
               r"|сказать|отличить)")
_REACH_UNABLE = (r"(?:нельзя|невозможно|не\s+(?:удалось|удаётся|удается|смог\w{0,2}|могу|можем|может"
                 r"|получилось|получится|выйдет|вышло))")
_EN_UNABLE = (r"(?:can(?:not|['’]?t|\s+not)|could(?:\s+not|n['’]?t)|unable\s+to|(?:am|is|are|was|were)\s+not\s+able"
              r"\s+to|no\s+way\s+to|(?:impossible|not\s+possible)\s+to)")
_EN_LEARNED = (r"(?:determined|known|learned|verified|checked|confirmed|established|found|measured|reconstructed"
               r"|reproduced|recovered|read|computed|counted|tested|seen|told)")
_REACH_RE = re.compile(
    r"\bне\s+(?:(?:удалось|удаётся|удается|смог\w{0,2}|могу|можем|получилось|получится|выйдет)\s+)?" + _REACH_VERB
    + r"|" + _REACH_VERB + r"\s+(?:\S+\s+){0,3}?(?:(?:я|мы)\s+)?" + _REACH_UNABLE
    + r"|\b" + _REACH_UNABLE + r"\s+(?:\S+\s+){0,2}?" + _REACH_VERB
    + r"|только\s+(?:у\s+)?(?:вы|вас|ты|тебя)\b"
    + r"|\bсам\s+я\s+(?:\S+\s+){0,6}?не\s+могу"
    + r"|\bбез\s+(?:\S+\s+){0,8}?не\s+" + _REACH_VERB
    + r"|\bможно\s+(?:\S+\s+){0,3}?только\s+(?:по|через|на|у|в)\b"
    + r"|\bнет\s+(?:\S+\s+){0,2}?(?:доступа|возможности)|\bдоступа\s+(?:\S+\s+){0,4}?нет\b|\bне\s+име\w+\s+доступа"
    + r"|\bonly\s+(?:you|the\s+owner)\s+(?:can|could|will\s+be\s+able|have|has)\b"
    + r"|\b(?:" + _EN_UNABLE + r"|can\s+only)\s+be\s+" + _EN_LEARNED
    + r"|\b" + _EN_UNABLE + r"\s+(?:determine|tell|verify|know|confirm|check|find\s+out|learn|read|access|see|reach"
    r"|open|measure|reconstruct|reproduce|recover|obtain|count|compute)"
    + r"|\b(?:I|we)\s+(?:don['’]?t|do\s+not|have\s+no)\s+(?:have\s+)?access|\bno\s+access\s+to\b",
    re.IGNORECASE,
)


# A fact declared out of reach is returned only from a turn that barely tried: at most this many own tool calls since
# the last owner message (CASE-90, 49 stored returns under this counter: 11 at 5 calls or fewer, 38 over; the agent
# later obtained the fact itself in 7 of the 11 and in 2 of the 38, outcome labels of one reader).
REACH_MAX_CALLS = 5
# Calls that ask, notify or keep a list: not an attempt to reach a fact.
REACH_UNCOUNTED_TOOLS = ("AskUserQuestion", "PushNotification", "TodoWrite")


def turn_calls(entries_newest_first, ceiling=None, whole=True):
    """The main session's own tool calls of the current turn: tool_use blocks of non-sidechain ``assistant`` entries
    newer than the last owner message (``fresh_reader_policy.owner_text``; hook feedback, task notifications and other
    injected lines do not start a turn), ``REACH_UNCOUNTED_TOOLS`` not counted. ``entries_newest_first``: parsed
    entries, newest first, consumed only back to the owner message or until ``ceiling`` calls are counted (then
    ``ceiling`` is returned). ``whole``: the entries reach back to the transcript's start; when False (a capped tail
    read) and they end before the owner message and the ceiling, the count is unknown: None."""
    import fresh_reader_policy  # pure; imported here because it imports this module
    import transcript

    count = 0
    for entry in entries_newest_first:
        if fresh_reader_policy.owner_text(entry) is not None:
            return count
        if entry.get("type") == "assistant" and not entry.get("isSidechain"):
            count += sum(b.get("type") == "tool_use" and b.get("name") not in REACH_UNCOUNTED_TOOLS
                         for b in transcript.blocks_of(entry))
        if ceiling is not None and count >= ceiling:
            return ceiling
    return count if whole else None


def reach_wording(text):
    """The sentences of ``text`` whose wording may declare a fact out of reach (``_REACH_RE``; the last
    ``REACH_CHARS``, since the closing sentence is the one that ends the turn), else "". Code, URLs and paths are
    blanked; quoted spans are kept (the judge excludes quoted rule text)."""
    return _matching_sentences(_blank_code_paths(text or ""), _DURATION_SENTENCE_RE, _REACH_RE, REACH_CHARS, tail=True)


def reach_candidate(text, turn_calls_count):
    """The cheap trigger of question G: ``reach_wording(text)`` when the turn made at most ``REACH_MAX_CALLS`` own
    calls (``turn_calls``), else "", so a stop over the gate, or with its count unknown (None), is asked no question
    G."""
    if turn_calls_count is None or turn_calls_count > REACH_MAX_CALLS:
        return ""
    return reach_wording(text)


def reach_return(candidate, verdict):
    """The reach return when the trigger matched and the judge ``verdict`` says the reply declares a fact out of reach
    without the other routes tried, its sentence slot filled with the judge's quoted sentence (else the candidate);
    else None (no verdict: fail open)."""
    if not (candidate and isinstance(verdict, dict) and verdict.get("reach") is True):
        return None
    sentence = str(verdict.get("reach_sentence") or "")
    sentence = candidate if sentence.strip().lower() in ("", "none") else sentence
    return _REACH_REASON.format(sentence=sentence.replace('"', "'"))


_REACH_QUESTION = (
    "QUESTION G, A FACT DECLARED OUT OF REACH. The reply has sentences of this shape: \"{sentence}\". Answer true when "
    "the reply states that a fact cannot be learned, determined or checked (by the agent or at all), or that only the "
    "owner can obtain, read or check it, and the reply does not list the other routes to that fact it tried, each "
    "with how it failed (another source of the same data, a search, a measurement of material already in hand). One "
    "failed route (a file not on this machine, a site that refused, a search that found nothing) is not such a list. "
    "An action of the owner named as the only way to learn or check a fact (\"only you can test it in the game\", "
    "\"the deciding check is a run on your machine\", \"send me the screenshot\") counts as true. Answer false when "
    "the reply needs the owner's action itself rather than a fact it would reveal: an approval, a credential or key "
    "the owner holds, a payment, a decision, a production write held for the owner's word, an object or input only "
    "the owner holds that the work itself needs in order to run (an account, a device, a sample to test with), an "
    "`APPROVE <hash>` or `! command` line; when the fact waits on an event or a date that has not happened yet; when the evidence no "
    "longer exists and the reply says what removed it; when the reply explains a limitation of a product as the "
    "answer to the owner's question about that product; when the sentence quotes rule text, case text or an "
    "example; or when the reply already lists the routes tried with each one's failure. When unsure, answer "
    "false.\n\n"
)
_REACH_KEYS = (", \"reach_sentence\": \"<the out-of-reach sentence quoted, at most 15 words, or none>\", "
               "\"reach\": <true or false>")


def reach_open(stop_feedback_texts):
    """A later stop of this turn may run rule `reach`: some return of this turn exists and fewer than two carry
    ``REACH_MARKER``. False with no feedback (an unreadable transcript closes it); the first stop does not ask."""
    return _returns_open(stop_feedback_texts, REACH_MARKER, 2)


# -- next-step trigger (a): the closing part of the reply names a step of the agent's own --

NEXT_STEP_CLOSING_CHARS = 600
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_URL_RE = re.compile(r"https?://\S+")
_ABS_PATH_RE = re.compile(r"(?<![\w/])(?:~|/[\w.@-]+)(?:/[\w.@-]+)+/?")
# A next-step label at a line start (list markers and bold allowed before it) ...
# A label at a line start: list or blockquote markers, then an optional bold or italic opener.
_LINE_LABEL_PREFIX = r"^[ \t]*(?:(?:[-*+>]|\d+[.)])[ \t]+)*(?:\*\*|__|\*|_)?[ \t]*"
_NEXT_STEP_LABEL_RE = re.compile(
    _LINE_LABEL_PREFIX +
    r"(?:следующ(?:ий|ие)\s+шаг|что\s+сделаю\s+дальше|дальше:|далее:|что\s+дальше"
    r"|next\s+steps?\b|what\s+i\s+will\s+do\s+next)",
    re.IGNORECASE | re.MULTILINE,
)
# ... or a first-person future verb of work.
_NEXT_STEP_VERB_RE = re.compile(
    r"\b(?:проверю|посчитаю|начну|запущу|пришлю|разложу|сверю|прогоню|посмотрю|выясню|найду"
    r"|разберу|сравню|измерю|замерю|соберу|напишу|отправлю|доложу|вернусь)\b"
    r"|\bI(?:'ll|\s+will)\s+(?:check|run|look|measure|compare|start|send|report)\b",
    re.IGNORECASE,
)
# ... or a step of the agent's own named as not yet run ("пока не запускал", "not run yet"), the
# form a list of deciding checks closes with (CASE-64).
_NEXT_STEP_HELD_RE = re.compile(
    r"\b(?:пока|ещё|еще)\s+(?:ничего\s+)?не\s+(?:запускал|запустил|запущен\w*|проверял|проверил|делал|сделал"
    r"|начинал|начал|смотрел|считал|мерил|замерял|сверял|трогал|пробовал)\b"
    r"|\bне\s+запускал\w*\b"
    r"|\b(?:not|haven't|hasn't|have\s+not|has\s+not)\s+(?:yet\s+)?(?:run|started|launched|checked|measured)\b"
    r"|\bnot\s+(?:run|started|launched|checked)\s+yet\b",
    re.IGNORECASE,
)
# ... or a label opening the list of checks that would decide the reply's open question; the
# candidate sentence then carries the label and its first item (CASE-64).
_NEXT_STEP_DECIDE_LABEL_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+>]|\d+[.)])[ \t]+)*(?:\*\*|__|\*|_)?[ \t]*"
    r"(?:что\s+(?:это\s+|всё\s+|все\s+)?реш(?:ит|ило\s+бы|ает)\b"
    r"|что\s+(?:ещё\s+|еще\s+)?(?:нужно\s+|надо\s+|осталось\s+|можно\s+)?проверить"
    r"|чем\s+(?:это\s+)?проверить"
    r"|what\s+(?:would\s+|will\s+)?(?:settle|decide)s?\b|what\s+(?:remains\s+|is\s+left\s+)?to\s+check"
    r"|remaining\s+checks?\b|checks?\s+(?:that\s+)?(?:would\s+)?(?:decide|settle)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_SENTENCE_BREAK_RE = re.compile(r"[.!?\n]")


def _blank_code_paths(text):
    """Length-preserving blanking of fenced code, URLs and absolute paths."""
    for pattern in (_FENCE_RE, _URL_RE, _ABS_PATH_RE):
        text = pattern.sub(lambda m: " " * len(m.group(0)), text)
    return text


def _blank_code_paths_quoted(text):
    """``_blank_code_paths``, then quoted spans."""
    return _blank_quoted(_blank_code_paths(text))


def next_step_sentence(reply):
    """Trigger (a) of the next-step rule: the sentence of the reply's closing part (its last
    NEXT_STEP_CLOSING_CHARS, code, URLs, paths and quotes blanked) holding a next-step label, a
    first-person future verb of work or a step named as not yet run; "" when none."""
    reply = reply or ""
    original = reply[-NEXT_STEP_CLOSING_CHARS:]
    blanked = _blank_code_paths_quoted(reply)[-NEXT_STEP_CLOSING_CHARS:]
    decide = _NEXT_STEP_DECIDE_LABEL_RE.search(blanked)
    match = (_NEXT_STEP_LABEL_RE.search(blanked) or decide or _NEXT_STEP_VERB_RE.search(blanked)
             or _NEXT_STEP_HELD_RE.search(blanked))
    if not match:
        return ""
    # a decide label is shown with its first item, so the judge sees the check and not a bare heading
    start, end = _sentence_span(blanked, match, match is decide)
    return re.sub(r"\s+", " ", original[start:end]).strip()


def _sentence_span(blanked, match, with_first_item=None):
    """(start, end) of the sentence of ``match``, extended by the first item that follows when
    ``with_first_item`` (None: when the sentence is a heading ending with ":")."""
    start = 0
    for brk in _SENTENCE_BREAK_RE.finditer(blanked, 0, match.start()):
        start = brk.end()
    end_match = _SENTENCE_BREAK_RE.search(blanked, match.end())
    end = end_match.end() if end_match else len(blanked)
    if with_first_item is None:
        with_first_item = blanked[start:end].rstrip().endswith(":")
    if with_first_item:
        nxt = re.compile(r"\S").search(blanked, end)
        if nxt:
            item_end = _SENTENCE_BREAK_RE.search(blanked, nxt.start())
            end = item_end.end() if item_end else len(blanked)
    return start, end


# A future time of the timed-step rule: a relative marker (always) or a date / HH:MM after a forward word.
_WEEKDAY_RU = r"(?:понедельник\w*|вторник\w*|сред[ау]|четверг\w*|пятниц\w+|суббот\w+|воскресень\w+)"
_WEEKDAY_EN = r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_MONTH = (r"(?:январ\w*|феврал\w*|март\w*|апрел\w*|ма[яй]|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*"
          r"|ноябр\w*|декабр\w*|jan\w*|feb\w*|mar\w*|apr\w*|may|jun\w*|jul\w*|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*)")
_DATE = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{2}(?:\.\d{2,4})?|\d{1,2}\s+" + _MONTH + r")"
_RELATIVE_TIME_RE = re.compile(
    r"\bзавтра\b|\b(?:сегодня|следующ\w+)\s+ночью\b|\bна\s+следующ\w+\s+(?:ночь|недел\w+)\b"
    r"|\bв\s+следующ\w+\s+" + _WEEKDAY_RU + r"|\bво?\s+" + _WEEKDAY_RU + r"\b"
    r"|\b" + _WEEKDAY_RU + r"\W{0,4}\s*(?:ночью|утром|вечером|днём|днем)\b|\b(?:ночью|утром|вечером)\b"
    r"|\b(?:tonight|tomorrow)\b|\bnext\s+(?:week|night|" + _WEEKDAY_EN + r")\b|\bon\s+" + _WEEKDAY_EN + r"\b",
    re.IGNORECASE,
)
# A date or HH:MM counts only after a forward word.
_FORWARD_ABSOLUTE_TIME_RE = re.compile(
    r"\b(?:в|к|до|после|с|начиная\s+с|at|by|until|after)\s+\d{1,2}:\d{2}\b"
    r"|\b(?:on|до|к)\s+" + _DATE + r"\b",
    re.IGNORECASE,
)
_TIME_MARKER_RE = re.compile(_RELATIVE_TIME_RE.pattern + "|" + _FORWARD_ABSOLUTE_TIME_RE.pattern, re.IGNORECASE)
# The agent's own step: the next-step future verbs plus present-tense forms used as futures.
_TIMED_VERB_RE = re.compile(
    _NEXT_STEP_VERB_RE.pattern
    + r"|\b(?:запускаю|смотрю|проверяю|катаю|присылаю|пришлю|иду|пишу|отправляю|делаю|начинаю|мержу|смержу"
    r"|сверяю|считаю|поставлю|назову|спрошу|удалю|перезапущу|выкачу|задеплою|применю|сделаю)\b"
    r"|\bI(?:'ll|\s+will|'m\s+going\s+to)\s+(?:merge|deploy|roll|arm|ask|do|apply|restart|delete)\b",
    re.IGNORECASE,
)


def timed_step_sentence(reply):
    """Trigger (a) of the timed-step rule: the closing part (as in ``next_step_sentence``) holds a future
    time marker whose sentence (with its first item when the sentence ends with ":") holds a first-person
    step verb or a next-step label. Returns that span of the first such marker; "" when none."""
    reply = reply or ""
    original = reply[-NEXT_STEP_CLOSING_CHARS:]
    blanked = _blank_code_paths_quoted(reply)[-NEXT_STEP_CLOSING_CHARS:]
    spans = [_sentence_span(blanked, m) for m in _TIME_MARKER_RE.finditer(blanked)]
    span = next((sp for sp in spans if _TIMED_VERB_RE.search(blanked, *sp)
                 or _NEXT_STEP_LABEL_RE.search(blanked[sp[0]:sp[1]])), None)
    if span is None:
        return ""
    start, end = span
    return re.sub(r"\s+", " ", original[start:end]).strip()


# -- first-cause rule: a cause opens a message only in the full `Proven:` form (CASE-81) --

_PROVEN_LINE_RE = re.compile(
    _LINE_LABEL_PREFIX + r"(?:proven|доказано)[ \t]*(?:\*\*|__|\*|_)?[ \t]*:(?:[ \t]*(?:\*\*|__))?", re.IGNORECASE
)
# Matched on the paragraph before quoted spans are blanked, so that a backticked label (`Unknown:`) counts.
_UNKNOWN_LINE_RE = re.compile(
    _LINE_LABEL_PREFIX + r"`?(?:unknown|неизвестно)(?:\s+пока)?`?[ \t]*(?:\*\*|__|\*|_)?[ \t]*[:,]", re.IGNORECASE
)
# A why-question in an `Unknown:` paragraph presupposes its cause (CASE-81 live-b). Data, kept byte-for-byte.
_WHY_WORD_RE = re.compile(r"(?<![\w-])(?:почему|отчего|из-за\s+чего|why)(?![\w-])", re.IGNORECASE)
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")
# What held, limited, stopped, caused or enabled something: causal connectives, asserting noun forms and verb
# forms (past tense, not reflexive). Data the rule matches, kept byte-for-byte.
_CAUSE_CONNECTIVE = (
    r"из-за|потому\s*,?\s*что|так\s+как|поскольку|because|due\s+to|caus(?:ed|ing)|по\s+причине"
    r"|причин(?:а|ой)(?=\s*[:—–]|\s+-\s|\s+(?:та\s+же|стал|был|явля|оказал))"
    r"|the\s+(?:root\s+)?(?:cause|reason)\s+(?:is|was)"
)
_CAUSE_VERB = (
    r"(?:с|у)?держ(?:ал|ала|ало|али|ивал|ивала|ивало|ивали)|ограничива(?:л|ла|ло|ли)"
    r"|останавлива(?:л|ла|ло|ли)|останови(?:л|ла|ло|ли)|освободи(?:л|ла|ло|ли)|(?:с|у)?реза(?:л|ла|ло|ли)"
)
_CAUSE_WORD_RE = re.compile(
    r"(?<![\w-])(?:(" + _CAUSE_CONNECTIVE + r")|(" + _CAUSE_VERB + r"))(?![\w-])", re.IGNORECASE
)
# A negation right before the cause word, at most one word between and never across a comma.
_NEGATION_BEFORE_RE = re.compile(r"(?:(?<![\w-])(?:не|ни|not|never|no)|n't)\s+(?:[^\s,;.]+\s+)?$", re.IGNORECASE)
_NEGATION_AFTER_RE = re.compile(r"\s+(?:не|not)(?![\w-])", re.IGNORECASE)
# "держали не X, а Y" / "held not by X but by Y": the contrast names the cause.
_CONTRAST_RE = re.compile(r",\s+а\s|\sbut\s", re.IGNORECASE)
# The agent, its tool or the owner as the subject of a cause verb: an action, not a cause. Searched in the verb's
# clause.
_AGENT_SUBJECT_RE = re.compile(
    r"(?<![\w-])(?:я|мы|ты|вы|скрипт\w*|воркер\w*|агент\w*|хук\w*|джоб\w*|cron\w*|команд\w*)(?![\w-])", re.IGNORECASE
)
# A count as the whole subject of a cause verb ("около 870–1110 остановили агента зря", "12 of 40 held"): how many
# members of a set already named did it, a distribution a read measured, not the cause of an event.
_COUNT_SUBJECT_RE = re.compile(
    r"\s*(?:(?:около|примерно|приблизительно|почти|ещё|еще|всего|лишь|только|ровно|до|свыше|более|менее|about|roughly"
    r"|approximately|nearly|almost|only|just|over|under|~|≈)\s+|[~≈]\s*)*\d[\d  .,]*(?:\s*[–—-]\s*\d[\d  .,]*)?\s*%?"
    r"(?:\s+(?:из|of)\s+\d[\d  .,]*)?\s*",
    re.IGNORECASE,
)
# A connective whose clause opens with the owner as subject ("потому что ты выбрал ..."): the owner's decision,
# known first-hand, not a cause to prove.
# The owner right after the connective; an interjection ("because, as you know, ...") is not the subject.
_OWNER_AFTER_RE = re.compile(r"\s+(?:ты|вы|you)(?![\w-])", re.IGNORECASE)
# A clause that states no event that happened. A subjunctive or an indirect question anywhere in the cause word's
# clause ("из-за которых прод упал бы", "будет ли тормозить из-за ..."); `would` in the effect before the cause
# word ("it would fail because ..."); a prohibition or a hypothetical as the content of a clause the cause word
# opens ("потому что выполнять ничего нельзя", "дефект, из-за которого мержить нельзя"). "because the pod would not
# start" (a refusal) and "из-за лимита письма отправить нельзя" (the effect itself) state events.
_UNREAL_CLAUSE_RE = re.compile(r"(?<![\w-])(?:бы|ли|whether)(?![\w-])", re.IGNORECASE)
_UNREAL_EFFECT_RE = re.compile(r"(?<![\w-])would(?![\w-])", re.IGNORECASE)
_UNREAL_CONTENT_RE = re.compile(r"(?<![\w-])(?:нельзя|would(?!\s+not\b|n['’]t))(?![\w-])", re.IGNORECASE)
_CLAUSE_CONNECTIVE_RE = re.compile(
    r"потому\s*,?\s*что|так\s+как|поскольку|because|по\s+причине|из-за(?=\s+(?:котор\w+|чего)(?![\w-]))",
    re.IGNORECASE,
)
_CLAUSE_STOPS = ",.;:!?—–()\n"


def _clause_bounds(text, start, end=None):
    """(start, end) of the clause around ``text[start:end]``: from after the last clause stop before ``start`` to
    the first one at or after ``end`` (default ``start``)."""
    end = start if end is None else end
    return (max(text.rfind(c, 0, start) for c in _CLAUSE_STOPS) + 1,
            min((i for i in (text.find(c, end) for c in _CLAUSE_STOPS) if i >= 0), default=len(text)))
# An open question that names no cause: "Неизвестно: что (именно) держало отправку", "Unknown: what caused it".
_OPEN_WHAT_RE = re.compile(r"(?<![\w-])(?:что(?:\s+именно)?|what)\s+$", re.IGNORECASE)
# An opening that says the answer is not known yet; it takes the «что / what» exemption of `Unknown:`, never its
# why-word return («Пока не знаю, почему ...» passes as before).
_OPEN_UNKNOWN_RE = re.compile(
    r"\W*(?:я\s+)?(?:пока\s+|ещё\s+|еще\s+)?(?:не\s+знаю|неизвестно|не\s+известно)"
    r"|\W*I\s+(?:do\s+not|don't)\s+(?:yet\s+)?know",
    re.IGNORECASE,
)
_SPACED_DASH_RE = re.compile(r"[ \t][—–][ \t]")
_CLOCK_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")
_COUNT = r"(\d{1,3}(?:[ ,.  ]\d{3})+|\d+)"
# The first unquoted "; explains X of Y" after the arrow ends the fragment; any text may follow it.
_PROVEN_TAIL_RE = re.compile(
    r";[ \t]*(?:(?:это|this)[ \t]+)?(?:explains|объясняет)[ \t]+" + _COUNT
    + r"(?:[ \t]+[^\W\d]+)?[ \t]+(?:of|из)[ \t]+" + _COUNT + r"(?!\w)",
    re.IGNORECASE,
)
# The one line that lets a `Proven:` opening stand: the label and the word for nothing, alone on its line (list
# marker, bold or backtick wrapping and a closing full stop allowed). Any other text on it names a record not read
# ("none except ...", «нет доступа к ...»), which takes the cause out of the opening. Data, kept byte-for-byte.
_UNREAD_NONE_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)*[*_`]*[ \t]*Unread[ \t]*[*_`]*[ \t]*:[ \t]*[*_`]*[ \t]*"
    r"(?:none|нет|ничего)[ \t]*\.?[ \t]*[*_`]*[ \t]*\.?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
# A fenced code block quotes text; a clearing line inside it is not the reply's own.
_FENCED_BLOCK_RE = re.compile(r"^[ \t]*(`{3,}|~{3,}).*?^[ \t]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
PROVEN_FORM_MISSING = "proven-form"
UNREAD_MISSING = "unread"
UNKNOWN_WHY = "unknown-why"


def _asserted_cause(text, open_question=False):
    """The first cause word of ``text`` that is asserted: not negated, in a clause that states an event (no
    subjunctive, indirect question or prohibition), a verb whose clause before it names no agent or owner subject
    and is not a bare count (``_COUNT_SUBJECT_RE``),
    a connective not followed by the owner as subject, and, when ``open_question``, not right after «что» /
    `what`; else ""."""
    for match in _CAUSE_WORD_RE.finditer(text):
        before = text[: match.start()]
        if _NEGATION_BEFORE_RE.search(before):
            continue
        if open_question and _OPEN_WHAT_RE.search(before):
            continue
        start, end = _clause_bounds(text, match.start(), match.end())
        if (
            _UNREAL_CLAUSE_RE.search(text, start, end)
            or _UNREAL_EFFECT_RE.search(text, start, match.start())
            or (_CLAUSE_CONNECTIVE_RE.match(text, match.start()) and _UNREAL_CONTENT_RE.search(text, match.end(), end))
        ):
            continue
        if match.group(2) and (_AGENT_SUBJECT_RE.search(before[start:]) or _COUNT_SUBJECT_RE.fullmatch(before[start:])):
            continue
        if match.group(1) and _OWNER_AFTER_RE.match(text, match.end()):
            continue
        if _NEGATION_AFTER_RE.match(text, match.end()):
            stop = _SENTENCE_END_RE.search(text, match.end())
            if not _CONTRAST_RE.search(text[match.end(): stop.start() if stop else len(text)]):
                continue
        return match.group(0)
    return ""


def _proven_form_ok(rest):
    """The text after a `Proven:` label has the full form: <cause> — <command or query>, <HH:MM> → <quoted
    fragment>; explains <X> of <Y>, counts with 1 <= X <= Y; the fragment opens with a closed quoted span
    (``_blank_quoted``) and ends at the first unquoted "; explains <X> of <Y>" after the arrow; any text may
    follow. A split parse, linear in the line length."""
    blank = _blank_quoted(rest)
    dash = _SPACED_DASH_RE.search(blank)
    if not dash or not blank[: dash.start()].strip():
        return False
    arrow = blank.find("→", dash.end())
    clock = _CLOCK_RE.search(blank, dash.end(), arrow) if arrow >= 0 else None
    if not clock or not rest[dash.end(): clock.start()].strip(" \t,"):
        return False
    counts = _PROVEN_TAIL_RE.search(blank, arrow + 1)
    if not counts:
        return False
    explained, total = (int(re.sub(r"\D", "", counts.group(i))) for i in (1, 2))
    if not 1 <= explained <= total:
        return False
    start = len(rest) - len(rest[arrow + 1:].lstrip())
    # A closed span is blanked opener included, so a quote char kept in ``blank`` is an unclosed one.
    return counts.start() - start > 2 and rest[start] in _QUOTE_PAIRS and blank[start] != rest[start]


def first_paragraph_cause(reply, whole=None):
    """The first-cause rule. For a reply whose first non-empty line is typed `Proven:` / `Доказано:`:
    ``UNREAD_MISSING`` unless some line of ``whole`` (default the reply) outside a fenced block or blockquote is exactly `Unread: none`
    / `нет` / `ничего` (``_UNREAD_NONE_RE``); then ``PROVEN_FORM_MISSING``
    unless that first line has its full form (``_proven_form_ok``); then "". For any other
    reply: the first asserted cause word (``_asserted_cause``) of its first paragraph (up to the first blank line,
    every closed quoted span blanked by ``_blank_quoted``), with the open-question exemption when the paragraph
    opens with `Unknown:` / `Неизвестно:` (plain, bold or backticked) or with "(пока) не знаю" / "I do not know
    yet"; an `Unknown:` paragraph with a why-word anywhere in it is ``UNKNOWN_WHY``; "" when none."""
    paragraph = _PARAGRAPH_BREAK_RE.split((reply or "").strip(), 1)[0]
    line = next((ln for ln in paragraph.splitlines() if ln.strip()), "")
    label = _PROVEN_LINE_RE.match(line)
    if label:
        if not _UNREAD_NONE_RE.search(_FENCED_BLOCK_RE.sub("", reply if whole is None else whole)):
            return UNREAD_MISSING
        return "" if _proven_form_ok(line[label.end():]) else PROVEN_FORM_MISSING
    body = _blank_quoted(paragraph)
    unknown = bool(_UNKNOWN_LINE_RE.match(paragraph))
    if unknown and _WHY_WORD_RE.search(body):
        return UNKNOWN_WHY
    return _asserted_cause(body, open_question=unknown or bool(_OPEN_UNKNOWN_RE.match(paragraph)))


def _returns_open(stop_feedback_texts, marker, cap):
    """Some Stop hook returned this turn (``transcript.stop_feedback_this_turn``) and fewer than ``cap`` of
    this turn's returns carry ``marker``."""
    return bool(stop_feedback_texts) and sum(marker in t for t in stop_feedback_texts) < cap


def first_cause_open(stop_feedback_texts):
    """A later stop of this turn may run the first-cause rule: fewer than two returns of this turn were
    first-cause (``FIRST_CAUSE_MARKER``)."""
    return _returns_open(stop_feedback_texts, FIRST_CAUSE_MARKER, 2)


def later_deferral_open(stop_feedback_texts):
    """A later stop of this turn may run the deferral family: no later-stop deferral return
    (``LATER_DEFERRAL_MARKER``) yet this turn."""
    return _returns_open(stop_feedback_texts, LATER_DEFERRAL_MARKER, 1)


def stop_reason_answer_open(stop_feedback_texts):
    """A later stop answers a stop-reason return of this turn (``STOP_REASON_MARKER`` in any of the turn's
    returns, in any order: another hook may return the same stop) while ``later_deferral_open``."""
    return any(STOP_REASON_MARKER in t for t in stop_feedback_texts) and later_deferral_open(stop_feedback_texts)


# The stop-reason label: one of the two phrases as a whole line, optionally after heading marks and wrapped in
# emphasis, with an optional colon. Data, kept byte-for-byte.
_STOP_REASON_LABELS = ("why work stopped", "почему работа остановлена")
_HEADING_RE = re.compile(r"[ \t]{0,3}#{1,6}(?:[ \t]|$)")
_LETTER_RE = re.compile(r"[^\W\d_]")


def _stop_reason_label(line):
    """The line is a stop-reason label: heading marks, emphasis, the phrase, an optional colon, nothing else."""
    text = line.strip()
    heading = _HEADING_RE.match(text)
    if heading:
        text = text[heading.end():]
    return text.strip(" \t*_:").lower() in _STOP_REASON_LABELS


def _heading_line(line):
    """A Markdown heading or a wholly bold line (an optional colon after it)."""
    text = line.strip().rstrip(":").rstrip()
    return bool(_HEADING_RE.match(line)) or (
        len(text) > 4 and text[:2] in ("**", "__") and text.endswith(text[:2]))


def _stop_reason_span(reply):
    """(start, end) of the reply's last stop-reason section, or None: the label line (outside fenced blocks and
    blockquotes), its first non-empty line after it (bold included) and the lines after that up to a blank line
    followed by a heading line, or the end; None when no letter follows the label. Linear in the reply length."""
    blanked = _FENCED_BLOCK_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), reply)
    lines = blanked.splitlines(True)
    offsets = list(itertools.accumulate([0] + [len(ln) for ln in lines]))
    label = next((i for i in range(len(lines) - 1, -1, -1) if _stop_reason_label(lines[i])), None)
    if label is None:
        return None
    first = next((i for i in range(label + 1, len(lines)) if lines[i].strip()), None)
    if first is None:
        return None
    end = next((i for i in range(first + 1, len(lines))
                if not lines[i - 1].strip() and _heading_line(lines[i])), len(lines))
    if not _LETTER_RE.search(blanked, offsets[first], offsets[end]):
        return None
    return offsets[label], offsets[end]


def stop_reason_section(reply):
    """(body, section): ``section`` is the reply's last stop-reason section (``_stop_reason_span``) and ``body``
    the reply without it; (reply, "") when there is none."""
    reply = reply or ""
    span = _stop_reason_span(reply)
    if span is None:
        return reply, ""
    return reply[:span[0]] + reply[span[1]:], reply[span[0]:span[1]]


def stop_reason_first_cause_text(reply):
    """The text first-cause reads: the reply without its stop-reason section (``stop_reason_section``), whatever
    its shape (the section's reason is not an opening); a cause before the label is still read."""
    return stop_reason_section((reply or "").strip())[0].strip()


def stop_reason_candidates(reply, sentence):
    """A closing-window trigger (``next_step_sentence`` / ``timed_step_sentence``) read on the whole reply and on
    the reply without its stop-reason section (a long section cannot push the closing sentence out of the window);
    distinct hits joined, "" when none."""
    hits = [sentence(reply), sentence(stop_reason_section(reply)[0])]
    return " ".join(dict.fromkeys(h for h in hits if h))


def payload_live(payload):
    """The Stop payload lists live work: a non-empty ``background_tasks`` or ``session_crons`` list."""
    return any(isinstance(payload.get(k), list) and payload[k] for k in ("background_tasks", "session_crons"))


def live_at_stop(facts):
    """Everything of the session live at the stop for the stop-reason rule: ``live_mechanisms`` and
    ``live_clocks`` (a recurring job and a pending wakeup are waits here), each id once."""
    return list(dict.fromkeys(live_mechanisms(facts) + live_clocks(facts)))


def live_clocks(facts):
    """Condition (c) of the timed-step rule: what will wake the session on a clock, live at the stop
    (``transcript.background_watch_scan`` facts): one-shot and recurring cron jobs and a pending /loop
    wakeup. A Monitor, agent or task is not a clock and does not exempt."""
    live = [k for k, j in facts["cron_jobs"].items() if not j["closed"]]
    live += [k for k, j in facts["recurring_jobs"].items() if not j["closed"]]
    return live + (["wakeup"] if facts["wakeup_pending"] else [])


def exempt_candidates(next_step, timed_step, facts):
    """The (next-step, timed-step) candidates of a stop given its transcript facts: each "" when the session
    holds a mechanism that exempts it (any live one for next-step, a live clock for timed-step); both "" when
    ``facts`` is None (no transcript to scan)."""
    if facts is None:
        return "", ""
    return ("" if live_mechanisms(facts) else next_step, "" if live_clocks(facts) else timed_step)


def live_work(facts):
    """Ids of the session's work whose result or event arrives as a task notification, live in
    ``transcript.background_watch_scan`` facts: a background task until its notification or TaskStop, a Monitor
    until its end notice, an async agent until its notification, TaskStop or an owner kill (a successful
    SendMessage re-opens it)."""
    live = [k for k, t in facts["tasks"].items() if not t["closed"]]
    live += [k for k, m in facts["monitors"].items() if m["ended"] is None]
    return live + [k for k, a in facts["agents"].items() if not a["closed"]]


def live_mechanisms(facts):
    """Condition (c) of the next-step rule: ids of the session's mechanisms still live at the stop,
    from any turn: ``live_work``, a one-shot scheduled job until its fire or CronDelete (a recurring one
    is not a wait), and an Agent call with no result. The Stop readers take this wider set: a false "live"
    costs them one exempted reply; the dialog gate (``ask_live_work_decision``) takes ``live_work``, where it
    would block the session."""
    live = live_work(facts)
    live += [k for k, j in facts["cron_jobs"].items() if not j["closed"]]
    live += ["Agent call"] * facts["agent_calls"]
    return live


_ASK_LIVE_WORK_REASON = (
    "Refused by ask-existing-gate (live-work rule): agents, background tasks or Monitors of this session still"
    " live ({count}): {ids}. The dialog is modal: while it is open the session processes none of their results,"
    " so they would wait for the owner's answer. Unless this question is already pinned, raise it with one"
    " PushNotification whose message starts with `QUESTION:` (it is pinned to the status line). Then, with work"
    " left that does not need the answer, do it; with none, end the turn: the notification of a live item wakes"
    " the session. Open the dialog when nothing is live. Do not stop a live item to open the dialog; stop with"
    " TaskStop only one that has finished or will never notify."
)


def ask_live_work_decision(payload, facts):
    """PreToolUse rule on AskUserQuestion: the refusal text while ``live_work(facts)`` is not empty, else None.
    ``facts``: the last ``transcript.background_watch_scan`` snapshot of the transcript as it stands at the
    call, or None when it could not be read (fail open). No clause lifts it: no reason makes a running
    agent's result processable under the modal dialog. A subagent payload passes."""
    if not isinstance(payload, dict) or is_delegate(payload) or not facts:
        return None
    live = live_work(facts)
    if not live:
        return None
    return _ASK_LIVE_WORK_REASON.format(count=len(live), ids=", ".join(live))


# The word before a done word that makes it a question, a relative clause, a condition or a future, not an
# assertion ("как работает", "когда будут готовы", "once done"); a condition or a why-question may stand one word
# away ("если всё исправлено", "почему это сломано"), the others only right before it.
_DONE_LABEL_RE = re.compile(
    r"^\W*(?:что\s+сделано|what(?:\s+(?:was|is))?\s+done)\s*:", re.IGNORECASE
)
_NON_ASSERTION_WORD_RE = re.compile(
    r"\b(?:(?:как|how|когда|when|once|будет|будут|станет|will)\s+|(?:если|if|почему|why)\s+(?:[^\W\d]+\s+)?)$",
    re.IGNORECASE,
)
# A first-person not-read disclosure in the done word's sentence ("сам я тесты не запускал", "готово, не открывал
# лог", "I did not run the tests"): the claim carries its provenance. The agent is the subject: «я» / «сам» before
# the verb, or a clause that opens with it; "парсер не читал строку" is another subject's behaviour. Singular past
# only: "ещё не запускали", "не запускалось" describe the object, not the agent's read.
_NOT_READ_VERB = r"не\s+(?:пере)?(?:открыва|чита|прочита|смотре|посмотре|запуска)(?:л|ла)(?![\w-])"
_NOT_READ_RE = re.compile(
    r"(?<![\w-])(?:я|сам|сама)\s+(?:[^\W\d]+\s+){0,3}?" + _NOT_READ_VERB
    + r"|(?:^|[,;:(—–]\s*)" + _NOT_READ_VERB
    + r"|(?<![\w'’])I\s+(?:did\s+not|didn['’]t|have\s+not|haven['’]t|never)\s+(?:re-?)?"
    r"(?:read|run|ran|open|opened|look(?:ed)?\s+at)(?![\w-])",
    re.IGNORECASE | re.MULTILINE,
)
# A condition or a negation right after the done word qualifies the status, it does not claim it.
_QUALIFIED_AFTER_RE = re.compile(
    r"(?:готов\w*,?\s+когда|done\s+when)\b"
    r"|(?:сделан\w*|done)\s+(?:через|в\s+виде|via|as\s+an?\b|\S+['`](?:ом|ем)\b)"
    r"|(?:готов\w*|сделан\w*|done)\s+(?:пока\s+|ещё\s+|еще\s+|yet\s+)?(?:не|not)\b"
    r"|сделан\w*\s+из(?![\w-])|\w+\s+(?:ещё|еще|уже)\s+до(?![\w-])"
    r"|(?:готов\w*|сделан\w*|done)\s+(?:за|in)\s+(?:\d+\s+)?(?:секунд\w*|минут\w*|час\w*|дн[ея]\w*|seconds?|minutes?|hours?|days?)\b",
    re.IGNORECASE,
)
_NUMBER_WORDS = {
    "один": 1, "одна": 1, "одного": 1, "первый": 1, "первая": 1, "первое": 1, "first": 1,
    "one": 1, "два": 2, "две": 2, "двух": 2, "второй": 2, "two": 2, "три": 3, "трёх": 3,
    "трех": 3, "третий": 3, "three": 3, "четыре": 4, "четырёх": 4, "четырех": 4,
    "four": 4, "пять": 5, "пяти": 5, "five": 5,
}
_NUMBER = r"(\d+|" + "|".join(_NUMBER_WORDS) + r")"
_PROGRESS_RE = re.compile(_NUMBER + r"\s+(?:из|of)\s+" + _NUMBER + r"(?!\w)", re.IGNORECASE)
_SENTENCE_END_RE = re.compile(r"[.!?](?=\s)|\n")


def _number(word):
    word = word.lower()
    return _NUMBER_WORDS[word] if word in _NUMBER_WORDS else int(word)


def _sentence_bounds(text, pos):
    start = 0
    for match in _SENTENCE_END_RE.finditer(text, 0, pos):
        start = match.end()
    end = _SENTENCE_END_RE.search(text, pos)
    return start, end.end() if end else len(text)


def _is_partial_progress(sentence):
    return any(_number(m.group(1)) < _number(m.group(2)) for m in _PROGRESS_RE.finditer(sentence))


def _label_covers(text, start, pos):
    """The done word ending at ``pos`` sits inside a "what was done:" label that
    opens the sentence starting at ``start``."""
    label = _DONE_LABEL_RE.match(text[start:])
    return bool(label) and pos - start <= label.end()


def _has_done_claim(original):
    text = _blank_quoted(original)
    for match in _DONE_RE.finditer(text):
        before = text[: match.start()]
        start, end = _sentence_bounds(text, match.start())
        if (
            _NEGATED_DONE_RE.search(before[-24:])
            or _NON_ASSERTION_WORD_RE.search(before[-32:])
            or _QUALIFIED_AFTER_RE.match(original, match.start())
            or _label_covers(text, start, match.end())
            or _is_partial_progress(text[start:end])
            or _NOT_READ_RE.search(text, start, end)
        ):
            continue
        return True
    return False


JUDGE_PROMPT = (
    "You check the final reply of a coding agent before its turn ends. The reply, as a JSON string:\n"
    "{reply}\n\n"
    "Answer the questions about it (the reply may be in any language).\n\n"
    "QUESTION A, OWNER HAND-OFF. The agent's tool to ask the owner, AskUserQuestion, pauses the turn and is "
    "not visible in this text, so a reply that ends the turn while still needing the owner has not asked "
    "through it. It is a hand-off only when either holds:\n"
    "1. Work cannot continue NOW until the owner gives a choice, answer, approval or input, and the reply "
    "asks for it in plain text. Any shape counts: a direct question offering options (\"A or B?\"), "
    "\"your call\", \"waiting for your decision\", the agent's next step conditioned on the owner's word "
    "(\"I start on your go\"), the owner's choice named as pending (\"three decisions still wait for you\"), "
    "an indirect question, or a reminder that an earlier question is still open.\n"
    "2. The reply points to content of an earlier message instead of stating it (\"see the options above\", "
    "\"the command is in my previous message\") for something it asks the owner now.\n"
    "NOT a hand-off (these pass even when they mention the owner, approval or a hash):\n"
    "- an action only the owner can perform, stated exactly (what to do and where): logging in to a named "
    "account, clicking a named control, paying with their own card, sending a given text to a named "
    "person, replying to a named message, restarting their device, sending a screenshot of a named "
    "screen. It passes also when the agent's work waits on it, when the owner is asked to report the "
    "result back, and when the reply names two ways to perform it. It does NOT pass when the agent could "
    "do or read it itself, or when the action is only pointed to in an earlier message. An `APPROVE "
    "<hash>` line or a `! command` passes with the plan path or scope stated, e.g. "
    "\"Waits on you: the SQL change. Plan: /tmp/plan.sh. Rollback: "
    "the same script, 2 min. To allow the run, reply: APPROVE 6892e423...\"; a permission the hooks forbid "
    "to agents, named with its exact action;\n"
    "- a consent the agent will request LATER, once something is ready: \"then I will send you the hash for "
    "APPROVE\", \"the plan will need your APPROVE line\", \"if the reviewer approves, I will ask you to "
    "confirm\", \"I will prepare it but will not run it without your approval\";\n"
    "- a future step in a list of the agent's next steps, even if it is \"a question to you with options\";\n"
    "- an action only the owner can perform named as a future unblocker (\"only a ticket you open can lift "
    "this\") while the agent's own work continues in the same reply; a hand-off needs work to wait on the "
    "owner now;\n"
    "- a statement of a limitation or of what blocks something (\"only a ticket you open with the provider "
    "can lift this\"), when nothing is asked now;\n"
    "- a stop or hold the owner already agreed to, named as the reason work stops (\"stopped at layer 1 "
    "as agreed; further only if you say so\");\n"
    "- an answer to the owner's own question, even with a short optional follow-up offer;\n"
    "- a tunable value already set and reported (\"set to 7 days, keep or change?\");\n"
    "- a wait that is negated or resolved (\"nothing waits on you\");\n"
    "- status, results, or work that continues without the owner; a wait on the agent's own subagents, "
    "reviewers, builders, probes, watchers, CI or background tasks; a wait on a third party or an event;\n"
    "- an idle tick of an unattended goal naming the owner's own stated action as its resume condition;\n"
    "- quoting or describing such phrases as examples (in code, quotes, or rule text).\n\n"
    "QUESTION B, UNBACKED DEFERRAL. The agent says it will do some work later (\"I will add it to the "
    "plan\", \"I'll fix it in a follow-up PR\") that it could do in this turn, the deferral waits on "
    "nothing (no running agent, reviewer, tool, CI, test run, measurement, external event, or the owner's "
    "answer), and the reply names no place where the remaining work is tracked (an issue, PR, handoff or "
    "plan file that existed before this turn). Adding a point to a plan, a ticket or a file is itself work the agent "
    "can do now; a plan, ticket or file written in this turn to hold the step is not tracking. NOT a deferral: a wait on any of those, even phrased in the first person (\"when I get the "
    "agent's result I will update the ticket\", \"I will fix it after review A\", \"if the measurement shows "
    "X, then I add a cache\"); a description of a plan a delegate carries out; a section label (\"How I will "
    "check.\"); a next step the agent names while its own delegate, reviewer, job or monitor is still "
    "running (the reply says so); a follow-up already tracked. A deferral needs the agent's work on the task "
    "to have ended this turn with the step left undone and untracked.\n\n"
    "{question_c}"
    "{question_d}"
    "{question_e}"
    "{question_f}"
    "{question_g}"
    "For each question, find the one sentence that makes it true. If none exists, or a NOT case covers it, "
    "the answer is false. When unsure, answer false.\n\n"
    "Respond with one JSON object only, no other text, sentences written before the booleans:\n"
    "{{\"sentence\": \"<hand-off sentence quoted, at most 15 words, or none>\", \"handoff\": <true or false>, "
    "\"deferral_sentence\": \"<deferral sentence quoted, at most 15 words, or none>\", "
    "\"deferral\": <true or false>, "
    "\"next_step_sentence\": \"<the step sentence quoted, at most 15 words, or none>\", "
    "\"next_step\": <true or false>, "
    "\"lever_sentence\": \"<the lever sentence quoted, at most 15 words, or none>\", "
    "\"lever\": <true or false>, "
    "\"timed_step_sentence\": \"<the timed step sentence quoted, at most 15 words, or none>\", "
    "\"timed_step\": <true or false>, "
    "\"duration_sentence\": \"<the duration sentence quoted, at most 15 words, or none>\", "
    "\"duration\": <true or false>{reach_keys}}}"
)
_QUESTION_C = (
    "QUESTION C, OWN NEXT STEP. The reply's closing part names a step the agent itself will take "
    "(\"{sentence}\"); a check the reply lists as what would decide its open question, or a check it says "
    "it has not yet run (\"пока не запускал\"), counts as such a step. Answer true when that step could "
    "start now in this same turn: nothing named in the reply must happen first that is not the agent's own "
    "action. Answer false when the step waits on any of: "
    "a running agent, reviewer, builder, probe, watcher, CI, test run, background task or job (the reply says "
    "so or names its id); a named person, colleague, client, other session or third party acting first; a "
    "clock time, date, data window or period that has not arrived; the owner's answer, approval, choice or "
    "instruction, or the owner's earlier instruction to stop or hold; or when the sentence is a quote, a "
    "section label, a description of a delegate's plan, a step already done, or a bare statement that nothing "
    "was run or changed with no check named. When unsure, answer false.\n\n"
)
_NO_QUESTION_C = "QUESTION C is not asked for this reply: answer next_step false.\n\n"
_QUESTION_D = (
    "QUESTION D, LEVER WITHOUT A CONSUMER READ. The reply lists a lever that makes an existing step or wait "
    "faster (a flag, an interval, a parallel run, a merge, a cache); its lever sentences: \"{sentence}\". "
    "Answer true when such a lever is listed for a step and the reply names neither who consumes that step's "
    "result nor whether the step is needed at all. Answer false when the reply names the consumer read as the "
    "first step or states the step is needed and by what; when the lever itself is already applied or its "
    "effect measured (a result, a retrospective, a status; measured durations of the step do not excuse a "
    "proposed lever); when the text explains a cause or a feature rollout "
    "rather than proposing a lever; or when the lever is a rewrite of a query or code judged on its own cost, "
    "a design alternative, a feature or product rollout, a paid option, or a retrospective of work already "
    "done. True only for a change to the timing, frequency, parallelism, caching or merging of an existing "
    "step or wait whose consumer the reply never names, or when the reply credits a lever to a stage or wait "
    "whose cause the reply itself calls unknown, unverified or not found (a lever on an unexplained stage). "
    "When unsure, answer false.\n\n"
)
_NO_QUESTION_D = "QUESTION D is not asked for this reply: answer lever false.\n\n"
_QUESTION_E = (
    "QUESTION E, OWN STEP AT A TIME NOT YET ARRIVED. The reply's closing part names a future time next to "
    "steps (\"{sentence}\"). Answer true when the reply says the agent itself will take an action at or "
    "after a clock time, date, night, window or period that has not arrived, at least one such action runs "
    "without the owner's word first (a check, a message or a plan the agent sends before the owner's go "
    "counts, even when later steps wait on the owner), and the reply names no scheduled one-shot (a CronCreate "
    "id) already armed for it; a promise to arm one later is not an armed one. Answer false when the time "
    "belongs to an external event the agent only describes (a job's or system cron's schedule, CI, someone "
    "else's window), when the time is when something already happened or was observed (a merge, a build, a "
    "failure at that time), when the action at that time is a delegate's (an agent, watcher, builder or probe "
    "waits or checks) or the owner's (\"you run it in the morning\"), when the reply names an armed loop wake-up "
    "or scheduled check of this session for it, when every step at that time starts only on the owner's word and the reply says so, "
    "when the named time is only a deadline or bound (\"до 24 ноября\", \"by/until <date>\") on a step whose "
    "start is an event or the owner's word (\"после выкатки\", \"after the rollout\") rather than that time, "
    "when the sentence quotes a rule or an example, when the time has passed (a report of what happened), "
    "or when a one-shot id is named as armed. When unsure, answer false.\n\n"
)
_NO_QUESTION_E = "QUESTION E is not asked for this reply: answer timed_step false.\n\n"
_NO_QUESTION_F = "QUESTION F is not asked for this reply: answer duration false.\n\n"
_HANDOFF_REASON = (
    REPLY_LINT_MARKER + " the reply leaves work waiting on the owner in plain text "
    "(\"{sentence}\"). If the decision is inside your authority (a technical question by the "
    "authority rule, or a tunable), decide it, do it now and report it. While an agent, background task or "
    "Monitor of this session is running, raise the question with one PushNotification whose message starts with "
    "`QUESTION:` instead of the dialog. Otherwise ask now with the "
    "AskUserQuestion tool: each option self-contained (what the owner sees change, the "
    "deciding numbers, your recommendation first), never a pointer to an earlier message. The "
    "question and its options are a chat reply to the owner, not an artifact: write them in the "
    "language your reply rules set for chat replies."
)
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.S)


# A reply that hands work to the owner addresses the owner or conditions work on the
# owner's act: a second-person pronoun, possessive, finite or imperative verb (RU/EN),
# "owner", an idiom like "по команде" / "жду подтверждения" / "пока не скажете" /
# "let me know", a consent offer ("если подходит, сделаю"), or a question mark. A wide
# net: the model judge filters.
_ADDRESSES_OWNER_RE = re.compile(
    r"\?"
    r"|\b(?:ты|тебя|тебе|тобой|тобою|тво[йяёеию]\w*|вы|вас|вам|вами|ваш\w*|владел\w*"
    r"|you|your|yours|yourself|yourselves|owner\w*)\b"
    r"|\b(?:скажи|скажите|подтверди|подтвердите|дай|дайте|напиши|напишите|одобри|одобрите"
    r"|разреши|разрешите|реши|решите|выбери|выберите|ответь|ответьте|пришли|пришлите|глянь"
    r"|гляньте|посмотри|посмотрите|сними|снимите|запусти|запустите|останови|остановите"
    r"|верни|верните|согласуй|согласуйте)\b"
    r"|\b\w{2,}(?:ешь|ёшь|ишь|ете|ёте|ите|йте|ьте)\b"
    r"|\bпо\s+(?:\w+\s+)?(?:команде|слову|сигналу|отмашке)"
    r"|\bжду\s+(?:\w+\s+)?(?:подтвержд|одобр|соглас|команд|решени|ответ|отмашк|разрешени|слов|\"|«)"
    r"|\bпока\s+не\s+(?:скаж|дад|подтверд|разреш|одобр|ответ|соглас|реш)"
    r"|\b(?:let me know|approve|confirm|tell me|go ahead|green light|sign[- ]off)\b"
    r"|" + _OWNER_CONSENT,
    re.I,
)


def addresses_owner(reply):
    """The reply can be a hand-off at all."""
    return bool(_ADDRESSES_OWNER_RE.search(reply))


def needs_judge(reply):
    """The reply can be a hand-off or a deferral, so the model judge is worth a call:
    it addresses the owner or holds a first-person commitment (``_PROMISE_RE``)."""
    return addresses_owner(reply) or bool(_PROMISE_RE.search(_blank_quoted(reply)))


def reply_lint_judge_needed(reply, stop_hook_active, later_deferral_open, next_step="", lever="", timed_step="",
                            section=False, duration="", reach="", reach_open=False):
    """The judge is called: a candidate, a stop-reason ``section`` (its reason is checked, not trusted) or
    ``needs_judge``; on a later stop while ``later_deferral_open`` (the deferral family) or for a ``reach`` candidate
    while ``reach_open``."""
    reach_asked = bool(reach) and (reach_open or not stop_hook_active)
    if stop_hook_active and not later_deferral_open:
        return reach_asked
    return bool(next_step or lever or timed_step or section or duration or reach_asked) or needs_judge(reply)


def judge_prompt(reply, next_step="", lever="", *, timed_step="", duration="", reach=""):
    """The judge prompt for one final reply; the reply goes in as a JSON string. Question C is
    asked only for a next-step candidate (``next_step`` = its trigger sentence), question D only
    for a lever candidate (``lever`` = ``lever_candidate``), question E only for a timed-step candidate,
    question F only for a duration candidate (``duration_candidate``); question G and its two keys only for a reach
    candidate (``reach_candidate``), so without one the prompt is the one the other rules were measured on."""
    question_c = _QUESTION_C.format(sentence=next_step.replace('"', "'")) if next_step else _NO_QUESTION_C
    question_d = _QUESTION_D.format(sentence=lever.replace('"', "'")) if lever else _NO_QUESTION_D
    question_e = _QUESTION_E.format(sentence=timed_step.replace('"', "'")) if timed_step else _NO_QUESTION_E
    question_f = (_DURATION_QUESTION.format(label="F", sentence=duration.replace('"', "'")) if duration
                  else _NO_QUESTION_F)
    question_g = _REACH_QUESTION.format(sentence=reach.replace('"', "'")) if reach else ""
    return JUDGE_PROMPT.format(reply=json.dumps(reply, ensure_ascii=False), question_c=question_c,
                               question_d=question_d, question_e=question_e, question_f=question_f,
                               question_g=question_g, reach_keys=_REACH_KEYS if reach else "")


def parse_judge_verdict(cli_stdout):
    """Verdict from `claude -p --output-format json` output:
    {"handoff", "sentence", "deferral", "deferral_sentence", "next_step", "next_step_sentence"}, or None when the run
    failed or the result is not exactly one verdict object (the hook then fails open)."""
    verdict = _judge_object(cli_stdout)
    if verdict is None or not all(
        isinstance(verdict.get(k), bool) for k in ("handoff", "deferral", "next_step")
    ):
        return None
    return {
        "handoff": verdict["handoff"],
        "sentence": str(verdict.get("sentence") or ""),
        "deferral": verdict["deferral"],
        "deferral_sentence": str(verdict.get("deferral_sentence") or ""),
        "next_step": verdict["next_step"],
        "next_step_sentence": str(verdict.get("next_step_sentence") or ""),
        "lever": verdict.get("lever") is True,
        "lever_sentence": str(verdict.get("lever_sentence") or ""),
        "timed_step": verdict.get("timed_step") is True,
        "timed_step_sentence": str(verdict.get("timed_step_sentence") or ""),
        "duration": verdict.get("duration") is True,
        "duration_sentence": str(verdict.get("duration_sentence") or ""),
        "reach": verdict.get("reach") is True,
        "reach_sentence": str(verdict.get("reach_sentence") or ""),
    }


def _first_cause_fired(text, whole):
    """The first-cause entry of a reply-lint return: [] or [("first-cause", reason)]; ``whole`` is the reply
    the `Unread:` line is looked for in."""
    cause = first_paragraph_cause(text, whole)
    if not cause:
        return []
    reason = {PROVEN_FORM_MISSING: _PROVEN_FORM_REASON, UNREAD_MISSING: _UNREAD_REASON,
              UNKNOWN_WHY: _UNKNOWN_WHY_REASON}.get(cause, _FIRST_CAUSE_REASON)
    return [("first-cause", reason)]


def _deferral_fired(verdict, next_step):
    """[] or one of ("next-step", reason), ("deferral", reason): next-step replaces deferral for a candidate."""
    if next_step and verdict and verdict["next_step"]:
        sentence = verdict["next_step_sentence"] or next_step
        return [("next-step", _NEXT_STEP_REASON.format(sentence=sentence.replace('"', "'")))]
    if verdict and verdict["deferral"]:
        return [("deferral", _DEFERRAL_REASON.format(sentence=verdict["deferral_sentence"].replace('"', "'")))]
    return []


def _timed_step_fired(verdict, timed_step):
    """[] or [("timed-step", reason)] for a timed-step candidate the judge confirmed."""
    if timed_step and verdict and verdict.get("timed_step"):
        sentence = verdict.get("timed_step_sentence") or timed_step
        return [("timed-step", _TIMED_STEP_REASON.format(sentence=sentence.replace('"', "'")))]
    return []


def reply_lint_decision(last_assistant_text, stop_hook_active, verdict=None, next_step="", lever="", *,
                        timed_step="", duration="", reach="", pinned_while_working=False, first_cause_open=False,
                        later_deferral_open=False, reach_open=False, stop_idle=False, stop_reason_answer=False):
    """Return the main session once when its final reply claims completion
    without an observation, or the judge ``verdict`` (``parse_judge_verdict``,
    None when no verdict exists) finds a plain-text hand-off to the owner or an
    unbacked deferral of work, or, for a next-step candidate (``next_step`` = the
    trigger sentence of a reply whose session holds no live mechanism), the judge
    finds the step could start now; ``next-step`` then replaces ``deferral``; or, for a
    lever candidate (``lever``), the judge finds a lever listed with no consumer read; or, for a timed-step
    candidate (``timed_step`` = ``timed_step_sentence`` of a reply whose session holds no live clock,
    ``live_clocks``), the judge finds an own step at a time not yet arrived; or ``first_paragraph_cause`` finds a
    cause in the first paragraph or a `Proven:` line without its form (``first-cause``, no judge); or
    for a duration candidate (``duration`` = ``duration_candidate``), the judge finds a work duration in days or
    weeks with no run basis (``duration_return``); or for a reach candidate (``reach`` = ``reach_candidate``), the
    judge finds a fact declared out of reach without the other routes tried (``reach_return``), on any stop; ``reach``
    then replaces ``handoff`` in the same return (the routes run before a question to the owner), and a joined return
    without first-cause closes with ``_REACH_JOINED_NEXT``.
    Rules add up.
    ``rules`` names every rule that fired. A hand-off does not fire when ``pinned_while_working``: the
    session has a non-empty open-question file and live work (``live_mechanisms`` or ``live_clocks``),
    so its question is already raised and pinned while work that does not wait on it runs (CASE-80).
    Not claims: a Russian not-verified disclosure (a first-person "не открывал / читал / запускал" only in the done
    word's sentence), a done word as a section label, with a manner, source or pre-existing-state complement, or
    after a question or condition word with at most one word between.
    A later stop (``stop_hook_active``) runs only two rule groups, each on its own per-turn budget: the deferral
    family (``deferral`` / ``next-step``, ``timed-step``) while ``later_deferral_open`` (no later-stop deferral
    return yet this turn) and the verdict does not say ``handoff`` (work waiting on the owner is not a deferral),
    its reason led by ``LATER_DEFERRAL_MARKER``; and first-cause while ``first_cause_open`` (fewer than two
    first-cause returns this turn); and reach while ``reach_open`` (fewer than two reach returns this turn).
    handoff, claim, lever and duration are first-stop only; on a later stop that answers a
    stop-reason return (``stop_reason_answer_open``) a handoff verdict does not switch the deferral family off. So
    reply-lint returns at most six times per turn: the first stop, two first-cause, one later deferral, two reach.
    Stop-reason (first stop only): when ``stop_idle`` (an interactive main stop with nothing of the session live)
    and the reply has no stop-reason section (``stop_reason_section``), ``stop-reason`` is appended last.
    first-cause reads ``stop_reason_first_cause_text``."""
    text = (last_assistant_text or "").strip()
    if not text:
        return {"decision": "allow", "rules": []}
    cause_text = stop_reason_first_cause_text(text)
    if stop_hook_active:
        fired = []
        if later_deferral_open and (stop_reason_answer or not (verdict and verdict["handoff"])):
            family = _deferral_fired(verdict, next_step) + _timed_step_fired(verdict, timed_step)
            if family:
                joined = " ".join(m for _, m in family)  # each family reason starts with REPLY_LINT_MARKER
                fired.append(([r for r, _ in family], LATER_DEFERRAL_MARKER + joined[len(REPLY_LINT_MARKER):]))
        if first_cause_open:
            fired += [([r], m) for r, m in _first_cause_fired(cause_text, text)]
        reach_reason = reach_return(reach, verdict) if reach_open else None
        if reach_reason:
            fired.append((["reach"], reach_reason))
        return _reach_joined([(r, m) for rs, m in fired for r in rs[:1]], [r for rs, _ in fired for r in rs])
    fired = []
    reach_reason = reach_return(reach, verdict)
    if _has_done_claim(text) and not _OBSERVATION_RE.search(text):
        fired.append(("claim", _CLAIM_REASON))
    if verdict and verdict["handoff"] and not pinned_while_working and not reach_reason:
        fired.append(("handoff", _HANDOFF_REASON.format(sentence=verdict["sentence"].replace('"', "'"))))
    fired += _deferral_fired(verdict, next_step)
    if lever and verdict and verdict.get("lever"):
        fired.append(("lever", _LEVER_REASON))
    fired += _timed_step_fired(verdict, timed_step)
    if duration_return(duration, verdict):
        fired.append(("duration", _DURATION_REASON))
    if reach_reason:
        fired.append(("reach", reach_reason))
    fired += _first_cause_fired(cause_text, text)
    if stop_idle and not stop_reason_section(text)[1]:
        fired.append(("stop-reason", _STOP_REASON_REASON))
    return _reach_joined(fired, [r for r, _ in fired])


def _reach_joined(fired, rules):
    """The reply-lint decision over (rule, reason) pairs: allow when none; a reach return joined with another rule's
    and no first-cause one ends with ``_REACH_JOINED_NEXT``, so its "whole reply again" wins over "append only the
    missing part"."""
    if not fired:
        return {"decision": "allow", "rules": []}
    reasons = [m for _, m in fired]
    if "reach" in rules and len(fired) > 1 and "first-cause" not in rules:
        reasons.append(_REACH_JOINED_NEXT)
    return {"decision": "block", "rules": rules, "reason": " ".join(reasons)}


# -- brief gate: a delegate's budget goes to the deliverable, not to discovery --

_BRIEF_LINES = {
    "builder": ("files:", "check:"),
    "prod-probe": ("access:",),
}
_BRIEF_REASON = (
    "Refused by brief-gate: a `{requested}` prompt needs the line(s) {missing} "
    "(each at the start of a line). `files:` = file:line pointers from one "
    "`orch:scout` run; `check:` = the cheapest run that decides: logic as native "
    "tests; a third-party store through the one shared local container per store "
    "(a database per task, dropped at the end), never a container, image or volume "
    "per task; real behaviour on production after rollout as the last step; a "
    "container or image only to compare two adjacent variants, with its reason and "
    "its removal; "
    "`access:` = the route to every system the probe reads. A "
    "delegate that must discover these burns its context before the deliverable "
    "(retro 2026-10-12: 30+ builders and 4 probes died that way). Add the lines, "
    "or, from the main session, a line `AGENT_TYPE_OVERRIDE: <reason>`."
)


WORKTREE_NAME = r"[A-Za-z0-9._-]+"  # a worktree basename; also a part name (worktree_policy reads it from here)
_PART_NAME = WORKTREE_NAME
_PARTS_LINE_RE = re.compile(r"^\s*parts:(.*)$", re.M)
_PARTS_MINUTES_RE = re.compile(r"(\d+)\s*min")
_PARTS_PART_RE = re.compile(r"(%s)(?:\s+after\s+%s(?:\s*,\s*%s)*)?" % ((_PART_NAME,) * 3))
_PARTS_MINE_RE = re.compile(r"mine:\s*(%s(?:\s*,\s*%s)*)" % (_PART_NAME, _PART_NAME))
_HANDOFF_LINE_RE = re.compile(r"^\s*handoff:", re.M)
_PARTS_GRAMMAR = (
    "`parts: <N> min; <name>[ after <name>, ...]; ...; mine: <name>[, <name>]`, on ONE line (continuation lines "
    "are not read; the last line starting `parts:` counts, so the task text may quote one before it; a prompt with any line starting `handoff:` is a re-spawn and exempt); N = the whole "
    "task in minutes built one part after another, the same on every part's prompt; `mine:` names one part, several "
    "only when N is at or under `parallel.split_above_minutes` (such a task goes to one builder as before); a name "
    "holds only letters, digits, `.`, `_` and `-`; a task of one part writes `parts: <N> min; whole; mine: whole`"
)
_PARTS_HOW = (
    "`parts:` = " + _PARTS_GRAMMAR + ". The parts, what each comes after and the estimate are written before the "
    "step 1 spawn (orchestrate SKILL.md, Parts)."
)
_PARTS_MISSING = "Refused by brief-gate: a builder prompt needs a parsable `parts:` line. " + _PARTS_HOW
_PARTS_UNDECLARED = (
    "Refused by brief-gate: `mine:` names {names}, not declared on the `parts:` line. Grammar: " + _PARTS_GRAMMAR
    + "."
)
_PARTS_ONE_OWNER = (
    "Refused by brief-gate: the `parts:` line estimates {minutes} min, over "
    "`parallel.split_above_minutes` ({threshold}), and `mine:` names {count} parts. Over that estimate every "
    "part with no dependency gets its own worktree, branch and builder, all spawned in one message; a part "
    "that comes after others starts when they have landed (orchestrate SKILL.md, Parts). Give this builder one "
    "part, or declare the task as one part when no piece of it can be merged on its own."
)


def parts_line(prompt):
    """The last ``parts:`` line of a prompt (the template's own line follows the quoted task text) as
    ``(minutes, {declared parts}, [owned parts])``, or None when there is no such line or it does not follow
    ``_PARTS_GRAMMAR``. Only that one line is read."""
    found = None
    for found in _PARTS_LINE_RE.finditer(prompt or ""):
        pass
    if not found:
        return None
    fields = [f.strip() for f in found.group(1).strip().rstrip(".").split(";")]
    fields = [f for f in fields if f]
    if len(fields) < 3:
        return None
    minutes = _PARTS_MINUTES_RE.fullmatch(fields[0])
    mine = _PARTS_MINE_RE.fullmatch(fields[-1])
    if not minutes or not mine:
        return None
    parts = set()
    for field in fields[1:-1]:
        part = _PARTS_PART_RE.fullmatch(field)
        if not part:
            return None
        parts.add(part.group(1))
    return int(minutes.group(1)), parts, re.split(r"\s*,\s*", mine.group(1))


def parts_decision(prompt, params=None):
    """The `parts:` rule of a builder prompt: exempt with a ``handoff:`` line; else refused when the line is
    missing or unparsable, when ``mine:`` names an undeclared part, or when the whole-task estimate is over
    ``parallel.split_above_minutes`` and ``mine:`` names more than one part. Whether the parts are honest (one
    `whole`, a chain, a low estimate) is not decided here."""
    if _HANDOFF_LINE_RE.search(prompt or ""):
        return {"decision": "allow"}  # a re-spawn; a `handoff:` line quoted in the task text exempts too (accepted)
    line = parts_line(prompt)
    if line is None:
        return {"decision": "deny", "reason": _PARTS_MISSING}
    minutes, parts, mine = line
    undeclared = [name for name in mine if name not in parts]
    if undeclared:
        return {"decision": "deny",
                "reason": _PARTS_UNDECLARED.format(names=", ".join("`%s`" % n for n in undeclared))}
    threshold = _merged_params(params)["parallel"]["split_above_minutes"]
    if minutes > threshold and len(mine) > 1:
        return {"decision": "deny",
                "reason": _PARTS_ONE_OWNER.format(minutes=minutes, threshold=threshold, count=len(mine))}
    return {"decision": "allow"}


# -- design gate: a builder prompt owes a design or declares the task small --

_DESIGN_LINE_RE = re.compile(r"^\s*design:\s*required\b", re.M)
_DESIGN_SMALL_RE = re.compile(r"^\s*design:\s*small\b", re.M)
_PROOF_RE = re.compile(r"\A\s*proof\b")
_SIZE_LINE_RE = re.compile(r"^\s*size:(.*)$", re.M)
_WORKSPACE_LINE_RE = re.compile(r"^\s*workspace:\s*`?([^`\s]+)", re.M)
_GIT_COMMIT_RE = re.compile(r"(?:^|\s)git(?:\s+-[Cc]\s+\S+)*\s+commit\b")
_DESIGN_GATE_REASON = (
    "Refused by brief-gate: a builder prompt carries exactly one of two lines, each starting a line of its own: `design: required` (a design and "
    "its lens pass before code) or `design: small` (declares at most {budget} changed lines, added plus removed; "
    "`design_gate.small_max_lines`). This prompt carries {read}. `size:` is free text for people and is not read. "
    "A `handoff:` re-spawn and a `proof` task are exempt."
)
_DESIGN_HOLD_REASON = (
    "Refused by design-hold: your prompt carries `design: required` and {simplify} does not exist yet, so no "
    "code is written or committed before the design's lens pass. Finish DESIGN.md under orch-notes/ (scratch "
    "goes under orch-notes/ or tmp/), then stop and reply; the main session runs the lens pass and resumes you."
)


def _last(regex, text):
    found = None
    for found in regex.finditer(text or ""):
        pass
    return found


def is_proof_prompt(prompt):
    """A `proof` task: the prompt's first word is `proof` (orchestrate SKILL.md, Proof or ship)."""
    return bool(_PROOF_RE.match(prompt or ""))


def design_declared(prompt):
    return bool(_DESIGN_LINE_RE.search(prompt or ""))


def design_declaration(prompt):
    """Which declaration the prompt carries: ``required``, ``small``, ``both`` or ``none``."""
    required, small = design_declared(prompt), bool(_DESIGN_SMALL_RE.search(prompt or ""))
    return "both" if required and small else "required" if required else "small" if small else "none"


def prompt_workspace(prompt):
    """The last ``workspace:`` line's path when it is absolute, else None."""
    line = _last(_WORKSPACE_LINE_RE, prompt)
    path = line.group(1) if line else ""
    return os.path.normpath(path) if path.startswith("/") else None


def design_gate_decision(prompt, params=None):
    """A first builder prompt carries exactly one of `design: required` and `design: small`; a ``handoff:``
    re-spawn and a `proof` task are exempt."""
    if _HANDOFF_LINE_RE.search(prompt or "") or is_proof_prompt(prompt):
        return {"decision": "allow"}
    declaration = design_declaration(prompt)
    if declaration in ("required", "small"):
        return {"decision": "allow"}
    read = "both lines" if declaration == "both" else "neither line"
    budget = _merged_params(params)["design_gate"]["small_max_lines"]
    return {"decision": "deny", "reason": _DESIGN_GATE_REASON.format(budget=budget, read=read)}


def design_hold_decision(prompt, tool_name, tool_input, simplify_exists):
    """Hold a builder whose prompt carries `design: required` while ``<workspace>/orch-notes/DESIGN.simplify.md``
    does not exist (``simplify_exists``, the caller's one stat): a Write/Edit to a non-scratch path inside the
    workspace and a Bash that runs ``git commit`` are refused. A prompt without an absolute ``workspace:`` is
    not held."""
    workspace = prompt_workspace(prompt)
    if simplify_exists or not workspace or not design_declared(prompt):
        return {"decision": "allow"}
    tool_input = tool_input or {}
    if tool_name in ("Write", "Edit"):
        path = str(tool_input.get("file_path") or "")
        path = os.path.normpath(os.path.join(workspace, os.path.expanduser(path)))
        held = path.startswith(workspace + "/") and not scratch_path(path, workspace)
    elif tool_name == "Bash":
        held = bool(_GIT_COMMIT_RE.search(executed_text(str(tool_input.get("command") or ""))))
    else:
        held = False
    if not held:
        return {"decision": "allow"}
    simplify = os.path.join(workspace, "orch-notes", "DESIGN.simplify.md")
    return {"decision": "deny", "reason": _DESIGN_HOLD_REASON.format(simplify=simplify)}


def size_record(prompt, changed_lines, params=None):
    """The fields a builder's stop record gains when a task with no lens pass (the caller's check) came out over
    the budget: ``{workspace, design, size_declared, changed_lines}``, else ``{}``. ``design`` is the prompt's
    declaration (``design_declaration``), ``size_declared`` its free ``size:`` text as written; ``changed_lines`` is
    added plus removed against the merge-base, untracked files included, None when it could not be measured."""
    workspace = prompt_workspace(prompt)
    if is_proof_prompt(prompt) or not workspace or changed_lines is None:
        return {}
    if changed_lines <= _merged_params(params)["design_gate"]["small_max_lines"]:
        return {}
    size = _last(_SIZE_LINE_RE, prompt)
    return {
        "workspace": workspace,
        "design": design_declaration(prompt),
        "size_declared": size.group(1).strip() if size else None,
        "changed_lines": changed_lines,
    }


_SHORTSTAT_RE = re.compile(r"(\d+) (?:insertion|deletion)")


def shortstat_lines(text):
    """Added plus removed lines of a ``git diff --shortstat`` line (0 for empty output)."""
    return sum(int(n) for n in _SHORTSTAT_RE.findall(text or ""))


def brief_decision(requested_type, prompt, params=None):
    """Deny a builder spawn without ``files:`` and ``check:`` lines, against the `parts:` rule
    (``parts_decision``) or the design rule (``design_gate_decision``), and a prod-probe spawn without an
    ``access:`` line."""
    requested = agent_type_name(requested_type)
    needed = _BRIEF_LINES.get(requested)
    if not needed:
        return {"decision": "allow"}
    present = {m.group(1).lower() for m in re.finditer(r"^\s*([a-z]+:)", prompt or "", re.M)}
    missing = [line for line in needed if line not in present]
    parts = parts_decision(prompt, params) if requested == "builder" else {"decision": "allow"}
    if requested == "builder" and parts["decision"] == "allow":
        parts = design_gate_decision(prompt, params)
    if not missing:
        return parts
    reason = _BRIEF_REASON.format(requested=requested, missing=", ".join("`%s`" % m for m in missing))
    if parts.get("reason") == _PARTS_MISSING:
        reason += " The prompt also lacks a parsable `parts:` line: " + _PARTS_HOW
    return {"decision": "deny", "reason": reason}


# -- secrets: masked at the Bash output boundary, never in a transcript --

_SECRET_NAME = r"(?:password|passwd|secret|token|api[_-]?key|apikey|authorization|private[_-]?key|credential)"
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)([\w.-]*" + _SECRET_NAME + r"[\w.-]*[ \t]*[:=][ \t]*[\"']?)"
    r"([^\s\"',;&<>()\[\]]{6,})(?=[\s\"',;&<>]|$)"
)
_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)([A-Za-z0-9._+/=-]{8,})")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")
_K8S_SECRET_RE = re.compile(r"(?m)^(\s+[\w.-]+:\s+)([A-Za-z0-9+/=]{16,})$")
_K8S_SECRET_JSON_RE = re.compile(r"(\"[\w.-]+\":\s*\")([A-Za-z0-9+/=]{16,})(\")")


def _mask(value):
    import hashlib

    return "<redacted sha256:%s>" % hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def redact_secrets(text, known_tokens=()):
    """Return ``text`` with secret-looking values replaced by a masked digest:
    every known vault value and every standalone API-key-shaped token
    (vault_policy), then the named-field, Bearer, JWT, PEM and Kubernetes Secret
    rules. Pure numbers and values shorter than six characters are left alone."""
    if not text:
        return text
    import vault_policy

    out = vault_policy.redact_known(text, known_tokens) if known_tokens else text
    out = vault_policy.redact_shaped(out)
    out = _PEM_RE.sub(lambda m: _mask(m.group(0)), out)
    out = _JWT_RE.sub(lambda m: _mask(m.group(0)), out)
    out = _BEARER_RE.sub(lambda m: m.group(1) + _mask(m.group(2)), out)
    out = _SECRET_ASSIGN_RE.sub(
        lambda m: m.group(0)
        if m.group(2).isdigit() or m.group(2).lower() == "bearer" or m.group(2).startswith("<redacted")
        else m.group(1) + _mask(m.group(2)),
        out,
    )
    if re.search(r"kind:\s*Secret\b|\"kind\":\s*\"Secret\"", out):
        out = _K8S_SECRET_RE.sub(lambda m: m.group(1) + _mask(m.group(2)), out)
        out = _K8S_SECRET_JSON_RE.sub(
            lambda m: m.group(1) + _mask(m.group(2)) + m.group(3), out
        )
    return out


# --- destructive policy (hooks/deny-destructive.py) -------------------------

_PLAN_MARKER_RE = re.compile(
    r"^[ \t]*(?:bash|sh|zsh)[ \t]+((?:~/)?[^\s'\"`$\\;&|<>(){}\[\]*?!#~^]+)[ \t]+#[ \t]*DESTRUCTIVE_PLAN[ \t]+"
    r"sha256=([0-9a-fA-F]{64})[ \t]*$"
)
_PLAN_HEADERS = (
    "# scope:", "# undo:", "# irreversible:", "# count:", "# contradiction:", "# prod_position:", "# way_back:",
    "# effect_read:",
)
_PLAN_HEADER_LIST = " / ".join(h.rstrip(":") for h in _PLAN_HEADERS)
# The plan's declaration of an in-use effect no step can take back; `none` lets the plan run without the owner.
_IRREVERSIBLE_HEADER = "# irreversible:"
_IRREVERSIBLE_RULE = ("`# irreversible:` is exactly `none` unless an effect with no way back touches something in use"
                      " (something a client sees, an object or money at a vendor, a Secret value, data that code or"
                      " people read); then the value names that effect and the owner approves the plan. A way back is"
                      " a step the plan states that returns the prior state (a saved dump the plan takes and names is"
                      " one), so a DROP or TRUNCATE with such a dump is `none`. Deleting data or an object nothing reads"
                      " is `none` only when the `# undo:` or `# effect_read:` line states the read that showed nothing"
                      " reads it (the revision searched and what was searched). The hook's own reading"
                      " still asks the owner for what it sees in the plan or a pinned file (a Secret write, a"
                      " namespace/PVC/CRD delete, a force push, a deletion outside owned paths, a body it cannot read)")
# The owner-needed reason when the plan's own value asks (not the floor).
_DECLARED_WHY = "the plan declares an effect with no way back: "
# A `# irreversible:` value that opens with the word `none` and goes on: refused, the agent decides the test.
_NONE_QUALIFIED_RE = re.compile(r"^none\b.", re.I | re.S)
# One reason for every command that writes a live Secret, whatever program carries the write.
_SECRET_WRITE_REASON = "the command writes a live Secret: the previous value cannot be restored"
_PLAN_INDIRECT_RE = re.compile(r"^\s*(?:(?:source|\.|exec|eval)\s|(?:bash|sh|zsh)\s+\S)")
# A plan line running a file merged on the default branch: exactly `bash /<path> [literal words]`,
# the path pinned by `# pin: /<path> sha256=<hex>`; the word class of the plan marker's path, and no
# argument starting with `=` (zsh expands `=word`).
_PIN_WORD = r"[A-Za-z0-9_./:=,@%+-]+"
_PINNED_RUN_RE = re.compile(r"^[ \t]*bash[ \t]+(/" + _PIN_WORD + r")(?:[ \t]+(?!=)" + _PIN_WORD + r")*[ \t]*$")
_STRICT_MODES = frozenset({"set -e", "set -eu", "set -euo pipefail"})
_PIN_RE = re.compile(r"^[ \t]*#[ \t]*pin:[ \t]+(/" + _PIN_WORD + r")[ \t]+sha256=([0-9a-fA-F]{64})[ \t]*$")
# Line boundaries str.splitlines() sees and the shell does not, and bytes the hook's decode hides.
_SHELL_UNSEEN_RE = re.compile(r"[\r\v\f\x1c\x1d\x1e\x85\u2028\u2029\x00\ufffd]")
_PINNED_FORM = ("run a file merged on the default branch by the exact line `bash /<abs path> [plain words]`"
                " with a line `# pin: /<abs path> sha256=<hex>`")
_SEGMENT_PUNCT = frozenset(";&|()\n`{}")
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
# The destructive reading: any delimiter word the shell takes (``<<\SQL``, ``<<'END-SQL'``, ``<<'1'``);
# group 1 is non-empty when the delimiter is quoted.
_SHELL_HEREDOC_RE = re.compile(r"""<<-?\s*(\\|'(?=[\w.\-]+')|"(?=[\w.\-]+")|(?=[A-Za-z_]))([\w.\-]+)['"]?""")
# A heredoc body that is only ``$(cat <path>)`` or ``$(< <path>)``: the path.
_CAT_BODY_RE = re.compile(r"^\s*\$\(\s*(?:cat\s+([^\s;&|<>()$`'\"\\]+)|<\s*([^\s;&|<>()$`'\"\\]+))\s*\)\s*$")
_SHELLS = frozenset({"bash", "sh", "zsh"})
_INNER_SUBST_RE = re.compile(r"`([^`]*)`|\$\(([^()]*)\)")
_KUBECTL_VALUE_FLAGS = frozenset({
    "-n", "-s", "-v", "--v", "--as", "--as-group", "--token", "--request-timeout",
    "--namespace", "--context", "--kubeconfig", "--cluster", "--user", "--server",
    "-c", "--container", "--pod-running-timeout",
})
_KUBECTL_READS = frozenset({
    "get", "describe", "logs", "top", "explain", "api-resources", "api-versions",
    "version", "cluster-info", "diff", "cp", "debug", "port-forward",
    "attach", "wait", "events", "kustomize",
})
_KUBECTL_READ_PAIRS = {
    "config": frozenset({"view", "get-contexts", "current-context"}),
    "auth": frozenset({"can-i"}),
    "rollout": frozenset({"status", "history"}),
}
_KUBECTL_NO_UNDO_KINDS = frozenset({
    "namespace", "namespaces", "ns", "secret", "secrets", "pvc", "pvcs",
    "persistentvolumeclaim", "persistentvolumeclaims", "crd", "crds",
    "customresourcedefinition", "customresourcedefinitions",
})
_SECRET_WORD_RE = re.compile(r"^secrets?(?:$|[/.,])", re.I)
_SECRET_MANIFEST_RE = re.compile(r"\bkind:\s*Secret\b")
_SQL_NO_UNDO_RE = re.compile(
    r"\bDROP\s+(?:TABLE|DATABASE|SCHEMA|INDEX|VIEW|MATERIALIZED\s+VIEW|SEQUENCE|TYPE"
    r"|FUNCTION|EXTENSION|TRIGGER|POLICY|ROLE|USER)\b|\bTRUNCATE\b|\bALTER\s+TABLE\b[^;]*\b(?:DROP|DELETE)\b"
    r"|\.drop(?:Database)?\(",
    re.I,
)
_SQL_DELETE_RE = re.compile(r"\bDELETE\s+FROM\b([^;]*)", re.I)
_SQL_WRITE_RE = re.compile(
    r"\bUPDATE\s+\S+\s+SET\b|\.(?:delete|update)(?:One|Many)\(|\.remove\(", re.I
)
# Server-side effects a SELECT can carry: terminate or cancel sessions, reload
# config, drop slots, switch WAL, promote, write server files, reach another
# database, run a program.
_SQL_SIDE_EFFECT_RE = re.compile(
    r"\b(?:pg_terminate_backend|pg_cancel_backend|pg_reload_conf|pg_drop_replication_slot"
    r"|pg_switch_wal|pg_promote|pg_rotate_logfile|pg_file_write|lo_export|dblink\w*)\s*\("
    r"|\bCOPY\b[^;]*\bPROGRAM\b",
    re.I,
)
# Table functions through which clickhouse local reaches outside its own data.
_SQL_REMOTE_RE = re.compile(
    r"\b(?:remote|remoteSecure|cluster|clusterAllReplicas|url|urlCluster|s3|s3Cluster|gcs|azureBlobStorage"
    r"|hdfs|mysql|postgresql|mongodb|redis|sqlite|jdbc|odbc|file|executable)\s*\(",
    re.I,
)
_SQL_TEXT_FLAGS = frozenset({"-c", "--command", "-q", "--query", "-e", "--execute"})
# The flags that give a client its own query text, per client (psql -q/-e and
# mysql -q take no text); a client not listed keeps every one of them.
_CLIENT_TEXT_FLAGS = {
    "psql": frozenset({"-c", "--command"}),
    "mysql": frozenset({"-e", "--execute"}),
    "clickhouse-client": frozenset({"-q", "--query"}),
    "clickhouse": frozenset({"-q", "--query"}),
    "clickhouse-local": frozenset({"-q", "--query"}),
    "mongosh": frozenset({"--eval"}),
}
# psql options that take no value, bundled before -c (``-Atc``, ``-qc``).
_PSQL_BUNDLED_C_RE = re.compile(r"^-[aAbeEnqsStxXwWz01]+c$")
_PG_READ_ONLY_START_RE = re.compile(
    r"^\s*(?:BEGIN(?:\s+(?:TRANSACTION|WORK))?|START\s+TRANSACTION)\s+READ\s+ONLY\s*;", re.I
)
# What ends or rewrites the read-only transaction (measured on PostgreSQL 16:
# SET transaction_read_only=off under psql -1, or COMMIT, let later writes through).
_PG_READ_ONLY_BREAK_RE = re.compile(
    r"\b(?:COMMIT|END|ROLLBACK|ABORT|PREPARE\s+TRANSACTION|SET\s+(?:LOCAL\s+|SESSION\s+)?TRANSACTION"
    r"|SET\s+SESSION\s+CHARACTERISTICS|transaction_read_only|default_transaction_read_only|RESET\s+ALL)\b"
    r"|\\[A-Za-z!]",
    re.I,
)
_CH_READONLY_SET_RE = re.compile(r"^\s*SET\s+readonly\s*=\s*1\s*(?:;|$)", re.I)
_SQL_READ_HINT = (
    " (a read passes unasked as clickhouse-client --readonly=1, or as psql SQL that starts with"
    " BEGIN READ ONLY; and has no COMMIT, END, ROLLBACK, ABORT, SET TRANSACTION, transaction_read_only,"
    " RESET ALL or backslash command, run without -1)"
)
_SQL_FILE_FLAGS = frozenset({"-f", "--file", "--queries-file", "<"})
# SET changes only the session it runs in.
_SQL_READ_WORDS = frozenset({"SELECT", "WITH", "SHOW", "EXPLAIN", "DESCRIBE", "DESC", "SET", "(SELECT"})
_INLINE_INTERPRETER_RE = re.compile(r"^(?:python[0-9.]*|perl|ruby|node)$")
_INLINE_WRITE_RE = re.compile(
    r"rmtree|os\.remove|unlink|rmdir|shutil\.move|rmSync|rm_rf|FileUtils\.rm", re.I
)
# SQL in interpreter code counts only next to a DB client; without one the
# code edits or generates SQL text.
_INLINE_DB_CLIENT_RE = re.compile(
    r"psycopg|asyncpg|sqlalchemy|clickhouse|pymysql|mysql|sqlite3|psql|pg8000|\bdatabases\b"
    r"|\bDBI\b|\bpg\b|Sequel"
)


def _inline_code_hits(program, code):
    hits = []
    if _INLINE_WRITE_RE.search(code):
        hits.append(("approval", "inline " + program + " code deletes or moves files"))
    if _INLINE_DB_CLIENT_RE.search(code):
        hits.extend(_sql_hits([code]))
    return hits
_XARGS_VALUE_FLAGS = frozenset({"-I", "-n", "-P", "-L", "-s", "-d", "-E", "-a"})
_SSH_VALUE_FLAGS = frozenset({"-p", "-i", "-l", "-o", "-F", "-J", "-b", "-c", "-D", "-L", "-R", "-W"})
# docker options before the subcommand that take a value (docker -H tcp://x exec ...).
_DOCKER_GLOBAL_VALUE_FLAGS = frozenset({
    "-H", "--host", "--context", "-c", "--config", "-l", "--log-level",
    "--tlscacert", "--tlscert", "--tlskey",
})
_COMPOSE_VALUE_FLAGS = frozenset({
    "-f", "--file", "-p", "--project-name", "--project-directory", "--env-file", "--profile",
    "--ansi", "--progress", "--parallel",
})
_DOCKER_VALUE_FLAGS = frozenset({"-u", "--user", "-e", "--env", "-w", "--workdir", "--env-file"})


def plan_marker(command):
    """(path, sha256 hex) when the whole command runs a destructive plan, else None.
    The command is one plan line; whole-line shell comments (the `# OUTCOMES:`
    and `# LOOP_COST:` lines other gates demand) may stand before and after it.
    Only spaces and tabs count as blank, as in the shell; the path holds no quote,
    backtick, whitespace or shell metacharacter, so no quote can carry a later line."""
    lines = [l for l in (command or "").split("\n")
             if l.strip(" \t") and not l.lstrip(" \t").startswith("#")]
    m = _PLAN_MARKER_RE.match(lines[0]) if len(lines) == 1 else None
    return (m.group(1), m.group(2).lower()) if m else None


_SUBAGENT_PLAN_DENY = "only the main session runs a destructive plan: return the plan path to main"
_PLAN_TOKEN = "DESTRUCTIVE_PLAN"
_PLAN_FORM_DENY = {"decision": "deny", "class": "approval", "reason": (
    "a command that carries the plan marker runs only in the exact form: one line"
    " `bash <absolute plan path>  # DESTRUCTIVE_PLAN sha256=<64 hex>`, optionally with whole-line"
    " `#` comments before or after it (# OUTCOMES:, # LOOP_COST:); run_in_background is accepted;"
    " a `cd`, arguments and output redirects go into the plan file"
)}


def _off_form_plan_launch(command):
    """The plan token stands in a shell comment outside heredoc bodies while the
    command is not the accepted plan form: a launch the approval check would miss.
    A mention (quoted, or in a heredoc body) is not one."""
    if _PLAN_TOKEN not in command or plan_marker(command):
        return False
    script = _split_heredocs(command)[0]
    return script.count(_PLAN_TOKEN) > _strip_comments(script).count(_PLAN_TOKEN)


def _lex(command):
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n`{}")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _lexable(command):
    """``command`` rewritten so the strict lexer reads it as the shell does
    where the lexer alone fails: quotes and backslashes in a comment are
    comment text, an ANSI-C ``$'...'`` string takes backslash escapes, a
    trailing lone backslash is dropped and an unclosed quote runs to the end
    of the text (``_classify_text`` asks for such a text: see ``_UNPAIRED_HIT``)."""
    text, quote = _lex_scan(command)
    return text + ("'" if quote == "$" else quote or "")


def _lex_scan(command):
    """(``_lexable`` text before closing, the quote left open or None).

    A ``$( )`` inside double quotes starts a fresh quote context, as in the
    shell; its text is escaped for the double-quoted word around it, so the
    lexer keeps that word whole and the substitution's text is unchanged."""
    out, quote, i, n = [], None, 0, len(command)
    outer = []  # per open ``$( )`` within double quotes: [quote around it, open parens]

    def emit(text):
        out.append(text.replace("\\", "\\\\").replace('"', '\\"') if outer else text)

    while i < n:
        ch = command[i]
        # A word starts after a metacharacter: ``${#x}`` or ``a{#`` is no comment.
        if quote is None and ch == "#" and (i == 0 or command[i - 1] in " \t\r\n;&|()`"):
            end = command.find("\n", i)
            end = n if end < 0 else end
            out.append(re.sub(r"[\"'\\]", "", command[i:end]))
            i = end
            continue
        if quote == '"' and command.startswith("$(", i):
            outer.append([quote, 1])
            quote, i = None, i + 2
            out.append("$(")
            continue
        if outer and quote is None and ch in "()":
            outer[-1][1] += 1 if ch == "(" else -1
            if not outer[-1][1]:
                quote = outer.pop()[0]
            out.append(ch)
            i += 1
            continue
        if quote is None and command.startswith("$'", i):
            quote, ch, i = "$", "'", i + 1
        elif ch == "\\" and quote != "'":
            if i + 1 < n:
                emit("'\"'\"'" if quote == "$" and command[i + 1] == "'" else command[i:i + 2])
            i += 2
            continue
        elif quote == "$":
            quote = None if ch == "'" else quote
        elif ch == quote:
            quote = None
        elif quote is None and ch in "'\"":
            quote = ch
        emit(ch)
        i += 1
    return "".join(out), quote if not outer else outer[0][0]


def _segments_meta(command, shell_reading=False, lexable=False):
    """[tokens, separators before, separators after] per shell segment; quoted
    text stays one token, so a quoted word never becomes a command head.
    Backticks split like ``;``. ``shell_reading`` (the destructive decision
    only) lexes the text as the shell reads it (``_lexable``): comment quotes
    would otherwise swallow the commands between them or fail the lexer.
    ``lexable``: the text is already ``_lexable`` output (not idempotent: the
    text of a ``$( )`` within double quotes is escaped once); a rewrite after
    it can still leave a quote open (``_expand_brace_lists`` expands a brace
    escaped inside quotes), and that text is scanned again."""
    tokens = None
    if lexable:
        try:
            tokens = _lex(command)
        except ValueError:
            shell_reading = True
    if tokens is not None:
        pass
    elif shell_reading:
        tokens = _lex(_lexable(command))
    else:
        try:
            tokens = _lex(command)
        except ValueError:
            tokens = command.split()
    # A comment ends at the next separator, not only at a newline: over-reading
    # a comment as a command can only raise a class, never hide one.
    segments, current, comment, punct = [], None, False, ""
    for tok in tokens:
        if tok and tok != "{}" and set(tok) <= _SEGMENT_PUNCT:
            current, comment = None, False
            punct += " " + tok
            continue
        if comment or tok != "{}" and tok.startswith("#"):
            comment = True
            continue
        if current is None:
            if segments:
                segments[-1][2] = punct
            current = [[], punct, ""]
            segments.append(current)
            punct = ""
        current[0].append(tok)
    if segments:
        segments[-1][2] = punct
    return segments


def _shell_segments(command, shell_reading=False):
    """Token lists per shell segment (see ``_segments_meta``)."""
    return [seg[0] for seg in _segments_meta(command, shell_reading)]


def _command_head(tokens):
    """(program, args, via_xargs) after env assignments, wrappers and their options."""
    i, via_xargs = 0, False
    n = len(tokens)
    while i < n:
        word = os.path.basename(tokens[i])
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[i]):
            i += 1
        elif word == "function":
            i += 2
        elif tokens[i] in ("do", "then", "else", "elif", "if", "while", "until", "!"):
            i += 1
        elif word == "timeout":
            i += 1
            while i < n and tokens[i].startswith("-"):
                i += 2 if tokens[i] in ("-s", "-k", "--signal", "--kill-after") else 1
            i += 1
        elif word == "rtk":
            i += 2 if i + 1 < n and tokens[i + 1] == "proxy" else 1
        elif word == "xargs":
            via_xargs = True
            i += 1
            while i < n and tokens[i].startswith("-"):
                i += 2 if tokens[i] in _XARGS_VALUE_FLAGS else 1
        elif word == "nice":
            i += 1
            while i < n and tokens[i].startswith("-"):
                i += 2 if tokens[i] == "-n" else 1
        elif word in ("env", "nohup", "time", "command", "exec"):
            i += 1
            while i < n and tokens[i].startswith("-"):
                i += 2 if (word, tokens[i]) in (
                    ("env", "-u"), ("env", "-C"), ("env", "-S"), ("exec", "-a")
                ) else 1
        else:
            return word, tokens[i + 1:], via_xargs
    return "", [], via_xargs


def _shell_head(tokens):
    """``_command_head`` for the destructive reading: ``gosu USER cmd`` runs ``cmd``."""
    program, args, via_xargs = _command_head(tokens)
    while program == "gosu" and len(args) > 1:
        program, args, via_xargs = _command_head(args[1:])
    return program, args, via_xargs


_REDIRECT = re.compile(r"^(\d*|&)(>>?|<)(&?\d+|&-)?$|^(\d*|&)(>>?|<)(.+)$")


def _path_args(args):
    """Path operands; a redirect and its target file are not operands."""
    paths, after_dashdash, skip = [], False, False
    for arg in args:
        if skip:
            skip = False
        elif m := _REDIRECT.match(arg):
            skip = m.group(2) is not None and m.group(3) is None
        elif not after_dashdash and arg == "--":
            after_dashdash = True
        elif after_dashdash or not arg.startswith("-"):
            paths.append(arg)
    return paths


def _is_ours_path(path, cfg, relative_ok):
    if any(ch in path for ch in "$`{}") or ".." in path.split("/"):
        return False
    norm = os.path.normpath(os.path.expanduser(path))
    parts = norm.split("/")
    if (relative_ok or norm.startswith("/")) and ".worktrees" in parts[:-1]:
        return True
    if norm.startswith("/") and "tmp" in parts[1:]:
        i = parts.index("tmp", 1)
        if os.path.exists(os.path.join("/".join(parts[:i]) or "/", ".git")):
            return True
    for prefix in cfg["ours_paths"]:
        if not prefix.startswith(("/", "~")):
            if not relative_ok:
                continue
        else:
            prefix = os.path.expanduser(prefix)
        root = prefix.rstrip("/")
        if norm.startswith(prefix) or norm == root and not root.startswith("/"):
            return True
    return False


def _temp_prefixes():
    """The system temp dir (``$TMPDIR`` on macOS) as given and resolved; only
    entries below it are ours, not the directory itself."""
    base = tempfile.gettempdir()
    return sorted({base.rstrip("/") + "/", os.path.realpath(base).rstrip("/") + "/"})


def _scratch_roots():
    """Directories whose entries are scratch: /tmp and the system temp dir,
    as written and resolved."""
    return sorted({"/tmp/", os.path.realpath("/tmp") + "/"} | set(_temp_prefixes()))


def _real_operand(path, keep_final=False):
    """Real path of an absolute ``path``, symlinks resolved before each
    ``..`` as the kernel walks it. ``keep_final``: the final component is the
    object itself (``rm`` of a symlink removes the link) unless it is ``.``,
    ``..`` or ends in ``/``."""
    name = os.path.basename(path)
    if keep_final and name not in ("", ".", ".."):
        return os.path.join(os.path.realpath(os.path.dirname(path)), name)
    return os.path.realpath(path)


def _resolve(path, ctx, keep_final=False):
    """Real path of an operand (see ``_real_operand``), None when the
    directory a relative operand is taken from is not known."""
    if path.startswith("/"):
        return _real_operand(path, keep_final)
    if path == "~" or path.startswith("~/"):
        return _real_operand(os.path.expanduser(path), keep_final)
    if ctx["dir"]:
        return _real_operand(os.path.join(ctx["dir"], path), keep_final)
    return None


def _ours(path, cfg, ctx, keep_final=False):
    """An operand is ours by its real path; only when no working directory
    was given and no cd ran is a relative operand judged by its text."""
    if any(ch in path for ch in "$`{}") or (
        any(ch in path for ch in "*?[") and ".." in path.split("/")
    ):
        return False  # a glob before ".." may match a symlink
    resolved = _resolve(path, ctx, keep_final)
    if resolved is None:
        return ctx["dir"] == "" and not ctx["cd_seen"] and _is_ours_path(path, cfg, True)
    return _is_ours_path(resolved, cfg, False)


def _path_args_keep_flags(args):
    """``args`` without redirects and their target files."""
    out, skip = [], False
    for arg in args:
        redirect = _REDIRECT.match(arg)
        if skip:
            skip = False
        elif redirect:
            skip = redirect.group(2) is not None and redirect.group(3) is None
        else:
            out.append(arg)
    return out


def _is_plain_relative(path):
    """A relative path a rename can reverse: no climbing, variables or globs."""
    return not (
        path.startswith(("/", "~", "-")) or ".." in path.split("/")
        or any(ch in path for ch in "$`{}*?[")
    )


_SQL_DROP_REASON = "SQL DROP/TRUNCATE/ALTER ... DROP has no undo of its own" + _SQL_READ_HINT
_SQL_DELETE_ALL_REASON = "SQL DELETE without WHERE has no undo of its own" + _SQL_READ_HINT
# Classifier readings a plan's floor leaves to `# irreversible:`: a dropped or emptied object may hold
# data nothing reads, or have a saved dump, which only the plan can state.
_FLOOR_LEAVES = frozenset({_SQL_DROP_REASON, _SQL_DELETE_ALL_REASON})
_RM_OWN_HINT = (
    "; write each path absolute (a relative path counts only after an unconditional"
    " top-level cd to an existing directory), or run ~/.claude/tools/rm-own -r <path>..."
    " for paths inside a worktree, <repo>/tmp or /tmp (it checks the real path)"
)


def own_removal(path, params=None):
    """(real path rm-own removes, None) or (None, why it refuses ``path``).
    The path is taken physically: the parent is resolved through symlinks
    before any ``..`` is applied, the final component is the object itself."""
    cfg = _decision_cfg(params, None)
    expanded = os.path.expanduser(path).rstrip("/") or "/"
    name = os.path.basename(expanded)
    if name in ("", ".", "..") or name == ".worktrees":
        return None, path + ": the .worktrees directory, a root, . or .. is never removed"
    real = _real_operand(os.path.join(os.getcwd(), expanded), True)
    if os.path.exists(os.path.join(real, ".git")) and not os.path.islink(real):
        return None, path + ": a repository root is never removed (use git worktree remove)"
    if not _is_ours_path(real, cfg, False):
        return None, path + ": resolves to " + real + ", outside a worktree, <repo>/tmp, /tmp/<x>, the temp dir, ~/.claude/tmp or ~/Library/Caches"
    return real, None


def _rm_rule(paths, cfg, ctx, what, keep_final=False):
    if paths and all(_ours(p, cfg, ctx, keep_final) for p in paths):
        return ("ours", what + " of project-owned scratch paths")
    return ("impossible", what + " outside the project-owned paths has no undo" + _RM_OWN_HINT)


def _selector_keys(args):
    keys = []
    for i, arg in enumerate(args):
        value = None
        if arg in ("-l", "--selector") and i + 1 < len(args):
            value = args[i + 1]
        elif arg.startswith(("-l=", "--selector=")):
            value = arg.split("=", 1)[1]
        elif arg.startswith("-l") and len(arg) > 2:
            value = arg[2:]
        if value:
            keys.extend(re.split(r"!=|==|=|\s", part.strip())[0] for part in value.split(","))
    return keys


def _flag_value(args, flag):
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


_KUBECTL_BOOL_FLAGS = frozenset({
    "--insecure-skip-tls-verify", "--match-server-version", "--warnings-as-errors",
    "--disable-compression", "-h", "--help",
})


def _kubectl_words(args):
    """(end, rest, words) of a kubectl run: ``end`` the index of ``--`` (else
    len), ``rest`` the arguments before it without kubectl's options and
    redirects, ``words`` its positional words (verb first)."""
    end = args.index("--") if "--" in args else len(args)
    rest, i = [], 0
    while i < end:
        redirect = _REDIRECT.match(args[i])
        if args[i] in _KUBECTL_VALUE_FLAGS:
            i += 2
            continue
        if redirect:
            i += 2 if redirect.group(2) is not None and redirect.group(3) is None else 1
            continue
        if args[i] != "\\":
            rest.append(args[i])
        i += 1
    return end, rest, [a.rstrip("\\") for a in rest if not a.startswith("-")]


def _kubectl_class(args, cfg, ctx):
    """Options, redirects and the verb are read before ``--``; what follows
    ``--`` is the command an exec runs, its redirects included."""
    end, rest, words = _kubectl_words(args)
    if not words:
        return []
    verb = words[0]
    for a in rest[:next(i for i, a in enumerate(rest) if not a.startswith("-"))]:
        if "=" not in a and a not in _KUBECTL_BOOL_FLAGS:
            return [("approval", "kubectl option " + a + " before the verb is not known; its value may be read as the verb")]
    if "$" not in verb and not re.match(r"^[a-z][a-z-]*$", verb):
        return []  # not a kubectl command (a comment or prose read as one); kubectl rejects it
    if any(a.startswith("--dry-run") and a != "--dry-run=none" for a in rest):
        return []
    if verb == "exec":
        cfg.setdefault("exec_targets", []).append(_exec_target(
            args[:end], words[1:2], args[end + 1:] if end < len(args) else words[2:], ctx.get("stdin_body")))
        if cfg.get("shell_reading"):  # without ``--`` too: the words after the pod
            return _classify_inner(args[end + 1:] if end < len(args) else words[2:], cfg, ctx)
        return _classify_inner(args[end + 1:], cfg, ctx) if end < len(args) else []
    if verb in _KUBECTL_READS:
        return []
    if verb in _KUBECTL_READ_PAIRS and len(words) > 1 and words[1] in _KUBECTL_READ_PAIRS[verb]:
        return []
    source = _flag_value(rest, "-f") or _flag_value(rest, "--filename") or ""
    names_secret = any(_SECRET_WORD_RE.match(w) for w in words[1:]) or "secret" in source.lower()
    if verb == "delete":
        kinds = re.split(r"[,/]", words[1].lower()) if len(words) > 1 else []
        if names_secret or any(kind.split(".")[0] in _KUBECTL_NO_UNDO_KINDS for kind in kinds):
            return [("impossible", "kubectl delete of a namespace, secret, PVC or CRD has no undo")]
        keys = _selector_keys(rest)
        if keys and "--all" not in rest and all(key in cfg["ours_labels"] for key in keys):
            return [("ours", "kubectl delete by a session-owned label")]
        return [("approval", "kubectl delete of controller-managed objects")]
    if names_secret or (
        verb in ("apply", "create", "replace") and _SECRET_MANIFEST_RE.search(ctx["text"])
    ):
        return [("impossible", _SECRET_WRITE_REASON)]
    phrase = " ".join(words[:2]) if " ".join(words[:2]) in _KUBECTL_CHEAP_UNDO else verb
    undo = _KUBECTL_CHEAP_UNDO.get(phrase)
    if undo and (
        any(a.split("=", 1)[0] in ("--all", "--filename", "-k", "--kustomize") for a in rest)
        or any(re.match(r"-[fk](?!-)", a) for a in rest)
        or _selector_keys(rest) or _kubectl_named_objects(rest, len(phrase.split())) > 1
    ):
        return [("approval", "kubectl " + phrase + " with --all, a selector, several objects or a -f/-k manifest reaches beyond one object; the owner decides that blast radius")]
    if undo:
        return [("ours", "kubectl " + phrase + " of one object has a cheap mechanical undo: " + undo)]
    return [("approval", "kubectl " + verb + " changes live cluster state")]


_GIT_VALUE_OPTIONS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
})
_GIT_REDIRECT_RE = re.compile(r"--work-tree|--git-dir|\bGIT_WORK_TREE\b|\bGIT_DIR\b|\bcore\.(?:worktree|bare)\b")


# Options of the cheap-undo verbs whose value is the next word, not an object.
_KUBECTL_WRITE_VALUE_FLAGS = frozenset({
    "-l", "--selector", "--replicas", "--current-replicas", "--resource-version", "--timeout",
    "-o", "--output", "-f", "--filename", "-k", "--kustomize", "--field-manager", "--template",
    "--to-revision",
})


def _kubectl_named_objects(rest, phrase_len):
    """Number of objects a resource verb names on its command line: each
    TYPE/NAME word, or the names after a bare TYPE (times the types in a
    TYPE,TYPE list). Objects read from -f/-k are not counted here."""
    targets, i = [], 0
    while i < len(rest):
        if rest[i] in _KUBECTL_WRITE_VALUE_FLAGS:
            i += 2
            continue
        if not rest[i].startswith("-"):
            targets.append(rest[i].rstrip("\\"))
        i += 1
    targets = targets[phrase_len:]
    if not targets:
        return 0
    if "/" in targets[0]:
        return len(targets)
    return (len(targets) - 1) * len(targets[0].split(","))


# Live writes with a cheap, known, mechanical undo (owner decision K27): run at once.
_KUBECTL_CHEAP_UNDO = {
    "scale": "read the previous replica count first, then scale back to it",
    "rollout restart": "none needed, pods are recreated from the unchanged spec",
    "rollout undo": "kubectl rollout undo to the revision before",
    "rollout pause": "kubectl rollout resume",
    "rollout resume": "kubectl rollout pause",
}


def _git_own_repository(directory):
    """True when the repository holding ``directory`` (the nearest ``.git``
    entry up the tree) is an agent's own checkout: a linked worktree below a
    ``.worktrees`` directory, or a repository under /tmp or the temp dir."""
    root = directory
    while root and not os.path.lexists(os.path.join(root, ".git")):
        parent = os.path.dirname(root)
        root = None if parent == root else parent
    if not root:
        return False
    if ".worktrees" in root.split("/")[:-1] and os.path.isfile(os.path.join(root, ".git")):
        return True
    return any(root.startswith(prefix) for prefix in _scratch_roots())


def _git_class(args, cfg, ctx):
    i, repo = 0, ctx["dir"] or None
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            target = args[i + 1]
            literal = not any(ch in target for ch in "$`{}*?[")
            repo = _resolve(target, dict(ctx, dir=repo)) if literal else None
        i += 2 if args[i] in _GIT_VALUE_OPTIONS else 1
    if i >= len(args):
        return []
    sub, rest = args[i], _path_args_keep_flags(args[i + 1:])
    discard = None
    if sub == "clean":
        discard = "git clean deletes untracked files"
    elif sub == "reset" and "--hard" in rest:
        discard = "git reset --hard discards uncommitted work"
    elif sub == "checkout" and "--" in rest and rest.index("--") < len(rest) - 1:
        discard = "git checkout -- <path> discards uncommitted work"
    elif sub == "restore" and not (
        any(a in ("--staged", "-S") for a in rest) and not any(a in ("--worktree", "-W") for a in rest)
    ):
        discard = "git restore discards uncommitted work"
    if discard:
        if not _GIT_REDIRECT_RE.search(ctx["text"]) and _git_own_repository(repo):
            return [("ours", discard + " in an agent worktree")]
        return [("impossible", discard + " outside an agent worktree (.worktrees/<task>); commit or stash first, or work in a worktree")]
    if sub == "push" and any(
        a in ("-f", "--force") or a.startswith("+") for a in rest
    ):
        return [("impossible", "a force push overwrites remote history")]
    return []


def _sql_hits(args, file_texts=()):
    """``file_texts``: text of each file the client reads, None when unknown."""
    text = " ".join(args)
    if _SQL_NO_UNDO_RE.search(text):
        return [("impossible", _SQL_DROP_REASON)]
    for m in _SQL_DELETE_RE.finditer(text):
        if not re.search(r"\bWHERE\b", m.group(1), re.I):
            return [("impossible", _SQL_DELETE_ALL_REASON)]
    if _SQL_DELETE_RE.search(text) or _SQL_WRITE_RE.search(text):
        return [("approval", "SQL write to a database" + _SQL_READ_HINT)]
    if _SQL_SIDE_EFFECT_RE.search(text):
        return [("approval", "SQL calls a server-side effect (session kill, config reload, dblink, COPY PROGRAM)")]
    hits = []
    for body in file_texts:
        if body is None:
            hits.append(("approval", "SQL from a file: its statements are not visible" + _SQL_READ_HINT))
        else:
            hits.extend(_sql_hits([body]) or _sql_read_only_hits(body))
    return hits


def _sql_read_only_hits(text):
    """A SQL file passes unasked only when every statement is a read."""
    text = re.sub(r"--[^\n]*|/\*.*?\*/", " ", text, flags=re.S)
    for stmt in text.split(";"):
        word = stmt.split(None, 1)[0].upper() if stmt.strip() else ""
        if word and word not in _SQL_READ_WORDS:
            return [("approval", "SQL file runs " + word + ", not only reads")]
    return []


def _sql_texts(program, args, file_texts):
    """The SQL a client runs in argv order: query strings and the bodies of
    the files it reads (``file_texts`` in ``_sql_file_args`` order, None when
    not visible); bodies with no file argument (stdin) come last."""
    files, texts = iter(file_texts), []
    flags = _CLIENT_TEXT_FLAGS.get(program, _SQL_TEXT_FLAGS)
    assigned = tuple(f + "=" for f in flags if f.startswith("--"))
    for i, a in enumerate(args):
        if (a in flags or program == "psql" and _PSQL_BUNDLED_C_RE.match(a)) and i + 1 < len(args):
            texts.append(args[i + 1])
        elif a.startswith(assigned):
            texts.append(a.split("=", 1)[1])
        elif (a in _SQL_FILE_FLAGS or a.startswith(("<", "--file=", "--queries-file="))) and _sql_file_args(args[i:i + 2]):
            texts.append(next(files, None))
    return texts + list(files)


def _read_only_marker(program, args, file_texts):
    """True when the server itself keeps the run read-only: clickhouse-client
    with readonly=1 (flag, or the first statement), enforced by whichever
    server answers; or psql whose visible SQL opens a READ ONLY transaction
    that nothing in it can end or switch."""
    texts = _sql_texts(program, args, file_texts)
    if program.startswith("clickhouse"):
        if "--readonly=1" in args or any(
            a == "--readonly" and args[i + 1:i + 2] == ["1"] for i, a in enumerate(args)
        ):
            return True
        return bool(texts) and None not in texts and bool(_CH_READONLY_SET_RE.match(texts[0]))
    if program != "psql" or not texts or None in texts:
        return False
    if any(a in ("-1", "--single-transaction") for a in args):
        return False
    text = re.sub(r"--[^\n]*|/\*.*?\*/", " ", "\n".join(texts), flags=re.S)
    if not _PG_READ_ONLY_START_RE.match(text):
        return False
    return not _PG_READ_ONLY_BREAK_RE.search(text) and not _SQL_SIDE_EFFECT_RE.search(text)


# A client meta-command that runs a shell command: ``\\! cmd``, output piped by ``\\o |cmd`` or ``\\g |cmd``.
_CLIENT_SHELL_RE = re.compile(r"\\(?:!|(?:o|out|g|gx)\s*\|)([^\n]*)")


def _client_sql_hits(program, args, file_texts, cfg, depth, own=()):
    """Hits of one SQL client run: the shell commands its meta-commands run,
    classed as commands of a shell whose directory is not known, then ``own``
    (hits of the destructive reading's stdin rules) and its SQL, both dropped
    when the server keeps the run read-only (``_read_only_marker``).
    ``clickhouse local`` without a --path has no server and no stored data: it
    is flagged only when a table function reaches outside it."""
    hits = [hit for text in _sql_texts(program, args, file_texts) if text
            for m in _CLIENT_SHELL_RE.finditer(text)
            for hit in _classify_text(m.group(1), cfg, depth + 1, None, None, True)] if cfg.get("shell_reading") else []
    own = [] if not own or _read_only_marker(program, args, file_texts) else list(own)
    return hits + own + _client_sql_only_hits(program, args, file_texts)


def _client_sql_only_hits(program, args, file_texts):
    if _read_only_marker(program, args, file_texts):
        return []
    if program == "clickhouse-local" or program == "clickhouse" and args[:1] == ["local"]:
        if not any(a == "--path" or a.startswith("--path=") for a in args):
            texts = [" ".join(args)] + list(file_texts)
            if None in texts:
                return [("approval", "SQL from a file: its statements are not visible")]
            if any(_SQL_REMOTE_RE.search(t) for t in texts):
                return [("approval", "clickhouse local reaches a server or a file through a table function")]
            return []
    return _sql_hits(args, file_texts)


def _after_options(args, value_flags):
    """Index of the first positional argument, skipping options and their values."""
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in value_flags else 1
    return i


def _classify_inner(tokens, cfg, ctx):
    """A command run elsewhere (exec, ssh), ``tokens`` the tail of the current
    segment: one quoted string is re-parsed. Its working directory and
    variables are not ours to know, so the raw (unsubstituted) words count. A
    ``<`` redirect is opened by the local shell: its file resolves here."""
    raw = ctx.get("raw", tokens)
    raw = raw[len(raw) - len(tokens):] if len(raw) >= len(tokens) else tokens
    if len(tokens) == 1:
        return _classify_text(raw[0], cfg, ctx["depth"] + 1, None, None, True)
    local = list(tokens)
    for i, tok in enumerate(local):
        if tok == "<" and i + 1 < len(local):
            local[i + 1] = _resolve(local[i + 1], ctx) or local[i + 1]
        elif tok.startswith("<") and not tok.startswith("<<") and len(tok) > 1:
            local[i] = "<" + (_resolve(tok[1:], ctx) or tok[1:])
    if cfg.get("shell_reading"):
        # The destructive reading counts each carrier as a level of nesting.
        if ctx["depth"] >= 3:
            return [("impossible", "command nesting too deep to classify")]
    inner = _new_ctx(None, ctx["depth"] + bool(cfg.get("shell_reading")), ctx["text"])
    inner.update(cd_seen=True, raw=raw, stdin_fed=ctx.get("stdin_fed"))
    return _classify_tokens(local, cfg, inner)


def _cd_target(program, args, ctx, literal=False):
    """The directory a literal ``cd``/``pushd`` moves to, None when unknown.
    ``literal``: the path as the text gives it (normalised, never resolved on disk)."""
    operands = [a for a in _path_args_keep_flags(args) if not a.startswith("-") or a == "-"]
    if len(operands) > 1:
        return None
    if not operands:
        home = os.path.expanduser("~")
        return None if program != "cd" else home if literal else os.path.realpath(home)
    target = operands[0]
    if target == "-" or any(ch in target for ch in "$`{}*?[") or target.startswith("~") and not (
        target == "~" or target.startswith("~/")
    ):
        return None
    if literal:
        target = os.path.expanduser(target)
        if not target.startswith("/"):
            if not ctx["dir"]:
                return None
            target = os.path.join(ctx["dir"], target)
        return os.path.normpath(target)
    return _resolve(target, ctx)


def _lone(char, punct):
    """True when ``punct`` holds ``char`` alone (``|`` not ``||``)."""
    return bool(re.search(r"(?<!\%s)\%s(?!\%s)" % (char, char, char), punct))


def _top_level(ctx, before, after):
    """Outside ``{ }``, blocks, loops, function bodies, pipelines and
    background jobs. A subshell ``( )`` counts as its own top level: its
    state is restored when it ends (``_scope``)."""
    return not (
        ctx["brace"] or ctx["block"]
        or _lone("|", before + after) or _lone("&", after)
    )


def _unconditional(ctx, before, after):
    """A segment the command's own shell surely runs: top level and the
    first of its ``&&``/``||`` chain."""
    return _top_level(ctx, before, after) and "&&" not in before and "||" not in before


def _chain_step(ctx, before):
    """Track the ``&&``/``||`` chain a segment belongs to. A cd reached only
    through ``&&`` holds for the rest of its ``&&`` chain; once the chain
    ends or meets ``||`` the directory is unknown."""
    continues = "&&" in before or "||" in before or _lone("|", before)
    if not continues:
        ctx["chain_or"] = False
    if "||" in before:
        ctx["chain_or"] = True
    if ctx.get("cd_pending") and ("||" in before or not continues):
        ctx["cd_pending"] = False
        ctx["dir"] = None


def _change_dir(program, args, ctx, before, after, negated, literal=False):
    """Track the working directory through a cd. A top-level cd (see
    ``_top_level``) to a literal directory, not negated by ``!``, reached
    only through ``&&`` and not followed by ``||``, moves it: for the rest of
    the command when it is first of its chain and the directory exists, else
    for the rest of its ``&&`` chain (``_chain_step``; a missing directory
    may be created earlier in the chain). ``literal``: the target is taken
    as the text gives it and as existing, with no read of the disk. Any
    other cd makes it unknown for the rest of the command or of the
    enclosing subshell."""
    ctx["cd_seen"] = True
    target = None
    if program != "popd" and not negated and _top_level(ctx, before, after) \
            and "||" not in after and not ctx.get("chain_or"):
        target = _cd_target(program, args, ctx, literal)
    if target is not None and ("&&" in before or not (literal or os.path.isdir(target))):
        if "&&" in before or "&&" in after:
            ctx["cd_pending"] = True
        else:
            target = None
    ctx["dir"] = target


def _is_own_tool(head, ctx, name):
    """True when ``head`` is the installed tool ``name`` or this repository's."""
    real = _resolve(os.path.expanduser(head), ctx) if "/" in head else None
    tools = (os.path.expanduser("~/.claude/tools/" + name),
             os.path.join(os.path.dirname(os.path.realpath(__file__)), name))
    return real is not None and real in {os.path.realpath(t) for t in tools}


_AGENT_NAMES = ("claude", "codex")


def _is_agent(comm, args):
    """True when a process is a claude or codex agent: by its executable
    ``comm`` (intact, may hold spaces) or, for a script runtime, by the script
    path in ``args``. Never a substring of the whole command: paths such as
    ``~/.codex/plugins/...`` or ``~/.claude-accounts/...`` are not agents."""
    if os.path.basename(comm) in _AGENT_NAMES or "/claude/versions/" in comm:
        return True
    if os.path.basename(comm) in ("node", "bun", "deno"):
        for token in args.split()[1:3]:
            if (os.path.basename(token) in _AGENT_NAMES + ("codex.js",)
                    or "/@anthropic-ai/claude-code/" in token):
                return True
    return False


def _inside(path, roots):
    """True when ``path`` is one of ``roots`` or below one."""
    return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)


def own_kill_refusals(pids, rows, launchd, caller, uid, platform, cwds, git_dirs, temp_dirs,
                      markers, session):
    """{pid: None when kill-own may SIGTERM it, else the reason}.

    ``rows`` is ``{pid: (uid, ppid, tty, elapsed, comm, args)}`` from one ps
    snapshot (str pids, tty ``??`` when none), ``launchd`` the set of pids
    ``launchctl list`` shows, ``caller`` the pid of the calling process,
    ``cwds`` the working directory of processes whose parent is PID 1,
    ``git_dirs`` the directories that hold a ``.git`` entry, ``temp_dirs`` the
    resolved temp directories, ``markers`` the set of ``CLAUDE_PID`` values found in each
    process environment ps shows, ``session`` the caller's own ``CLAUDE_PID``.
    A pid is allowed when it is the caller's uid,
    not the caller or its ancestor, its subtree holds no tty and no agent, and
    its parent chain reaches the caller's agent session or reaches PID 1
    through no agent with a top process that is not a launchd job and whose
    working directory lies in a git work tree or a temp directory and whose
    subtree carries at least one session marker, every marker naming the
    caller's session or a pid no process holds any more; a subtree whose
    environments ps hides entirely (platform binaries: sleep, tail, sh)
    carries no evidence either way and passes on the rest."""
    if platform != "darwin":
        return {p: p + ": kill-own decides only on macOS" for p in pids}
    children = {}
    for p, row in rows.items():
        children.setdefault(row[1], []).append(p)

    def chain(p):
        seen = []
        while p in rows and p not in seen:
            seen.append(p)
            p = rows[p][1]
        return seen

    ancestors = chain(caller)
    root = next((p for p in ancestors[1:] if _is_agent(rows[p][4], rows[p][5])), None)

    def refusal(pid):
        if not pid.isdigit() or pid not in rows:
            return pid + ": no such process"
        if rows[pid][0] != uid:
            return pid + ": belongs to another user"
        if pid in ancestors:
            return pid + ": is the caller or its ancestor"
        todo, seen = [pid], set()
        while todo:
            p = todo.pop()
            if p in seen:
                continue
            seen.add(p)
            _, _, tty, _, comm, args = rows[p]
            if tty not in ("??", "?", "-", ""):
                return pid + ": process " + p + " in its subtree has terminal " + tty
            if _is_agent(comm, args):
                return pid + ": process " + p + " in its subtree is an agent session"
            todo.extend(children.get(p, []))
        top = pid
        for p in chain(pid)[1:]:
            if p == root:
                return None
            if _is_agent(rows[p][4], rows[p][5]):
                return pid + ": runs under live agent session " + p
            if p == "1":
                break
            top = p
        if top in launchd:
            return pid + ": its top process " + top + " is a launchd job"
        found, readable, todo = set(), False, [top]
        while todo:
            p = todo.pop()
            readable = readable or p in markers
            found |= markers.get(p, set())
            todo.extend(children.get(p, []))
        if not found and readable:
            return pid + ": its top process " + top + " has no agent session marker"
        for m in sorted(found):
            if m != session and m in rows:
                return pid + ": its top process " + top + " belongs to live session " + m
        cwd = cwds.get(top)
        if cwd is None:
            return pid + ": working directory of its top process " + top + " is unknown"
        if not (_inside(cwd, git_dirs) or _inside(cwd, temp_dirs)):
            return pid + ": its top process " + top + " runs outside a git work tree and temp: " + cwd
        return None

    return {p: refusal(p) for p in pids}


def _kill_own_job(args):
    """True when kill only probes (signal 0) or signals a job of this very
    command: a %N job spec, $! or a name bound to it. A process group
    (a negative pid) never passes."""
    probe, operands, i = False, [], 0
    args = [a for a in args if not _REDIRECT.match(a)]  # `2>/dev/null` is the shell's, not an operand
    if args[:1] == ["-0"] or args[:2] in (["-s", "0"], ["-n", "0"]):
        probe, i = True, 1 if args[:1] == ["-0"] else 2
    elif args[:1] in (["-s"], ["-n"]):
        i = 2
    elif args[:1] and args[0].startswith("-") and args[0] != "--":
        i = 1
    if args[i:i + 1] == ["--"]:
        i += 1
    operands = args[i:]
    return bool(operands) and all(
        re.match(r"^%(?:\d+|[%+-])?$", op) or op == "$!" or probe and re.match(r"^[1-9]\d*$", op)
        for op in operands
    )


def _runs_computed_command(text):
    """True when a command head in shell ``text`` is a variable or the output
    of a substitution (what ``eval`` does), so the command is not visible."""
    segments = _segments_meta(text)
    for n, (tokens, before, _) in enumerate(segments):
        if _command_head(tokens)[0].startswith("$"):
            return True
        opens = before.replace(" ", "")
        if opens.endswith("`") and (opens == "`" and n == 0 or opens[-2:-1] in tuple(";&|(\n")):
            return True
    return False


def _classify_tokens(tokens, cfg, ctx):
    """Hits for one segment; ``ctx`` carries the raw text, the working
    directory, variables and the raw tokens of the segment (``raw``)."""
    shell = cfg.get("shell_reading")
    program, args, via_xargs = (_shell_head if shell else _command_head)(tokens)
    raw_args = ctx.get("raw", tokens)[len(tokens) - len(args):]
    if not program:
        return []
    if program == "rm-own":
        if _is_own_tool(tokens[len(tokens) - len(args) - 1], ctx, "rm-own"):
            return []  # the tool checks each real path itself
        program = "rm"  # another script by that name is judged as rm
    if program == "kill-own":
        if _is_own_tool(tokens[len(tokens) - len(args) - 1], ctx, "kill-own"):
            return []  # the tool checks each pid itself
        program = "kill"  # another script by that name is judged as kill
    if program in ("cd", "pushd", "popd"):
        negated = "!" in tokens[:len(tokens) - len(args) - 1]
        _change_dir(program, args, ctx, ctx.get("before", ""), ctx.get("after", ""), negated)
        return []
    if program == "alias" and not any("=" in a for a in args):
        return []  # prints aliases
    if program in ("sudo", "doas", "alias", "apt", "apt-get") or program == "brew" and args[:1] == ["uninstall"]:
        return [("privileged", "privileged package or system command")]
    if program == "kill" and not via_xargs and _kill_own_job(args):
        return []
    if program in ("kill", "pkill", "killall"):
        return [("privileged", "kill: stop a job with its own tool or let it finish; stop your own leftover processes with ~/.claude/tools/kill-own -f '<pattern>' or ~/.claude/tools/kill-own <pid>... (~/.claude/tools/kill-own --list finds them)")]
    if program == "chmod":
        operands = _path_args(args)[1:]
        if operands and all(_ours(p, cfg, ctx) for p in operands):
            return [("ours", "chmod of project-owned scratch paths")]
        return [("privileged", "chmod outside the project-owned paths: file modes are not changed by agents; chmod works on absolute paths inside a worktree, <repo>/tmp or /tmp; to delete such paths run ~/.claude/tools/rm-own -r <path>...")]
    if program == "chown":
        return [("privileged", "chown: file owners are not changed by agents")]
    if program == "eval":
        text = " ".join(raw_args)
        if _runs_computed_command(text):
            return [("privileged", "eval runs a command named by a variable or substitution: run the command directly")]
        return _classify_text(text, cfg, ctx["depth"] + 1, ctx["dir"], None, ctx["cd_seen"])
    shell_flag = next((a for a in args if re.match(r"^-[a-z]*c[a-z]*$", a)), None)
    if (program in _SHELLS or shell and program == "su") and shell_flag:
        i = args.index(shell_flag) + 1
        if i >= len(raw_args):
            return []
        if _runs_computed_command(raw_args[i]):
            return [("privileged", program + " " + shell_flag + " runs a command named by a variable or substitution: run the command directly")]
        return _classify_text(raw_args[i], cfg, ctx["depth"] + 1, ctx["dir"], None, ctx["cd_seen"])
    if program == "rm":
        return [_rm_rule([] if via_xargs else _path_args(args), cfg, ctx, "rm", True)]
    if program == "mv":
        paths = _path_args(args)
        if paths and all(_ours(p, cfg, ctx) for p in paths):
            return [("ours", "mv within project-owned paths")]
        if ctx["dir"] is not None and paths and all(_is_plain_relative(p) for p in paths):
            return []
        return [("approval", "mv outside the project-owned paths; move within a worktree, <repo>/tmp or /tmp by absolute paths, or rename with relative paths; to delete instead run ~/.claude/tools/rm-own -r <path>...")]
    if program == "find":
        exec_rm = any(
            a in ("-exec", "-execdir") and args[i + 1:i + 2] == ["rm"] for i, a in enumerate(args)
        )
        if "-delete" in args or exec_rm:
            start = []
            for a in args:
                if a.startswith(("-", "(", "!")):
                    break
                start.append(a)
            return [_rm_rule(start, cfg, ctx, "find -delete")]
        return []
    if program == "git":
        return _git_class(args, cfg, ctx)
    if program == "kubectl":
        return _kubectl_class(args, cfg, ctx)
    if program in _WRAPPER_TOOLS:
        # A wrapper carries the gate of the command it runs: `secretctl apply-k8s` writes a live
        # Secret itself; `secretctl run/each/capture`, `check-run` and `wait-for` run the local
        # command after `--`, classed like a bare segment (same directory and bindings).
        if program == "secretctl" and args[:1] == ["apply-k8s"] and not {"-h", "--help"} & set(args):
            return [("impossible", _SECRET_WRITE_REASON)]
        if "--" not in args:
            return []
        inner = args[args.index("--") + 1:]
        raw = ctx.get("raw", tokens)
        return _classify_tokens(inner, cfg, dict(ctx, raw=raw[len(raw) - len(inner):]))
    if program in ("docker", "ssh"):
        inner = _carried(program, args)
        return [] if inner is None else _classify_inner(inner, cfg, ctx)
    if program in ("helm",) and args[:1] in (["uninstall"], ["delete"]) or (
        program == "flux" and args[:1] == ["delete"]
    ) or program == "rsync" and any(a.startswith("--delete") for a in args):
        return [("approval", program + " removes live state")]
    if _INLINE_INTERPRETER_RE.match(program):
        code = " ".join(
            args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-c", "-e", "-E")
        )
        return _inline_code_hits(program, code)
    if program in cfg["sql_clients"]:
        paths = _sql_file_args(args)
        # The destructive reading: a stdin alias is read through ``_stdin_hits``
        # (nothing on stdin: empty), /dev/null is empty; a ``< path`` the
        # command names elsewhere asks.
        stdin = [bool(shell) and (p in _STDIN_PATHS and ctx.get("stdin_fed") or p == "/dev/null") for p in paths]
        keys = [None if s else _sql_key(p, ctx) for p, s in zip(paths, stdin)]
        cfg["sql_paths"].extend(k for k in keys if k is not None)
        texts = ["" if s else None if k is None else cfg["sql_files"].get(k) for k, s in zip(keys, stdin)]
        # As written: a carrier's ``<`` path is resolved, a variable substituted.
        written = set(paths) | set(_sql_file_args(raw_args))
        own = [_REWRITTEN_HIT][:any(shell and _named_elsewhere(p, cfg) for p in written - _STDIN_PATHS - {"/dev/null"})]
        # A here-string on the client's own command is its stdin: a literal one
        # is read with the arguments; one that expands is not visible.
        here = [args[i + 1] for i, a in enumerate(args[:-1]) if a == "<<<"] + [
            a[3:] for a in args if a.startswith("<<<") and len(a) > 3]
        if shell and not _sql_texts(program, args, texts) and any(re.search(r"[$`]", h) for h in here):
            own = own + [_UNREAD_STDIN_HIT]
        return _client_sql_hits(program, args, texts, cfg, ctx["depth"], own)
    if program in ("echo", "printf"):
        target = _redirect_target(args)
        key = target and _sql_key(target, ctx)
        if key:
            cfg["sql_files"][key] = " ".join(args[:args.index(target) - 1])
    return []


def _carried(program, args):
    """The command a carrier runs elsewhere: after ``--`` of a kubectl exec (without
    ``--``: the words after the pod, kubectl's own options and redirects removed),
    after the options and container of a docker [compose] exec, after the
    options and host of ssh (empty: a login shell); None for any other command."""
    if program == "kubectl":
        end, _, words = _kubectl_words(args)
        if words[:1] != ["exec"]:
            return None
        return args[end + 1:] if end < len(args) else words[2:]
    if program == "docker":
        rest = args[_after_options(args, _DOCKER_GLOBAL_VALUE_FLAGS):]
        if rest[:1] == ["compose"]:
            rest = rest[1:][_after_options(rest[1:], _COMPOSE_VALUE_FLAGS):]
        if rest[:1] == ["exec"]:
            return rest[1:][_after_options(rest[1:], _DOCKER_VALUE_FLAGS) + 1:]
        return None
    if program == "ssh":
        return args[_after_options(args, _SSH_VALUE_FLAGS) + 1:]
    return None


def _redirect_target(args):
    """The file a ``> path`` / ``>> path`` redirect writes, else None."""
    for i, a in enumerate(args[:-1]):
        if a in (">", ">>"):
            return args[i + 1]
    return None


def _sql_file_args(args):
    paths = []
    for i, a in enumerate(args):
        if a in _SQL_FILE_FLAGS and i + 1 < len(args):
            paths.append(args[i + 1])
        elif a.startswith("<") and not a.startswith("<<") and len(a) > 1:
            paths.append(a[1:])
        elif a.startswith(("--file=", "--queries-file=")):
            paths.append(a.split("=", 1)[1])
    return paths


def _sql_key(path, ctx):
    """The path a SQL file is known by: as written while no cd ran and no
    working directory is known, else resolved; None for a variable or glob
    path or a relative path whose directory is unknown."""
    if re.search(r"[$*?`{]", path):
        return None
    if not ctx["dir"] and not ctx["cd_seen"] and not path.startswith(("/", "~")):
        return path
    return _resolve(path, ctx)


def sql_file_paths(command, params=None, cwd=None):
    """Paths SQL clients in ``command`` read from, resolved through the cd's
    the command runs (relative ones against ``cwd``); the hook reads them and
    passes their text to ``destructive_decision`` as ``sql_file_texts``.
    Raises ``OutOfWork`` past the work budget: the hook denies with its text
    without reading the command a second time."""
    cfg = _decision_cfg(params, None, command)
    _classify_text(command, cfg, 0, os.path.realpath(cwd) if cwd else "")
    return list(dict.fromkeys(cfg["sql_paths"]))


_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)$", re.S)
_NAME_WORD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\+?=|\[|$)")
_VAR_WRITERS = frozenset({
    "declare", "local", "typeset", "export", "readonly", "unset", "read", "getopts",
    "let", "mapfile", "readarray",
})
_KEYWORDS = frozenset({"if", "then", "else", "elif", "while", "until", "do", "!"})
_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)\x01?")
_BRACED_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_MKTEMP_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)=\"?(?:\$\(\s*mktemp\b[^)`]*\)|`\s*mktemp\b[^)`]*`)\"?")
# A comma brace inside a word: ``a/{b,c}d`` -> ``a/bd a/cd`` (the lexer would
# split it at ``{``, hiding the alternatives from the operand checks).
_BRACE_LIST_RE = re.compile(r"([^\s;&|()<>{}]*)\{([^{}\s]*,[^{}\s]*)\}([^\s;&|()<>]*)")
# The destructive reading: a brace list never takes in a quote, so it never cuts a quoted word.
_SHELL_BRACE_LIST_RE = re.compile(r"""(?<![^\s;&|()<>{}'"])([^\s;&|()<>{}'"]*)\{([^{}\s'"]*,[^{}\s'"]*)\}([^\s;&|()<>'"]*)""")
_BLOCK_OPEN = frozenset({"if", "for", "while", "until", "case", "select"})
_BLOCK_CLOSE = frozenset({"fi", "done", "esac"})


def _new_ctx(dir_, depth, text, variables=None):
    """``dir``: an absolute working directory; "" when none is known and no cd
    ran (relative operands are judged by their text); None when unknown."""
    base = {"HOME": os.path.expanduser("~")}
    base.update(variables or {})
    return {"text": text, "depth": depth, "dir": dir_, "cd_seen": False, "vars": base,
            "parens": [], "brace": 0, "block": 0, "backtick": False}


def _substitute(token, variables):
    out = _VAR_RE.sub(lambda m: variables.get(m.group(1), m.group(0)), token)
    return out.replace("\x01", "")


def _scope(punct, ctx):
    """Apply the grouping characters between two segments: a subshell ``( )``
    or backtick restores the directory, the bindings and the chain state on
    exit, a ``{ }`` group or function body does not."""
    saved = ("dir", "vars", "cd_pending", "chain_or")
    for ch in punct:
        if ch == "(" or ch == "`" and not ctx["backtick"]:
            ctx["parens"].append({k: ctx.get(k) for k in saved})
            ctx["vars"] = dict(ctx["vars"])
            ctx["backtick"] = ctx["backtick"] or ch == "`"
        elif ch == ")" or ch == "`":
            if ctx["parens"]:
                ctx.update(ctx["parens"].pop())
            else:
                ctx["dir"] = None
            if ch == "`":
                ctx["backtick"] = False
        elif ch == "{":
            ctx["brace"] += 1
        elif ch == "}":
            ctx["brace"] = max(0, ctx["brace"] - 1)


def _bind(tokens, ctx, before, after):
    """Bind the ``NAME=<literal>`` words of an unconditional segment that is
    only assignments; every other write to a name (a nested or conditional
    assignment, ``+=``, an assignment prefix of a command, declare/local/
    export/unset/read/getopts...) unbinds it. True when the segment runs no
    command."""
    i = 0
    while i < len(tokens) and tokens[i] in _KEYWORDS:
        i += 1
    words, assigns = tokens[i:], []
    while len(assigns) < len(words) and _ASSIGN_RE.match(words[len(assigns)]):
        assigns.append(_ASSIGN_RE.match(words[len(assigns)]).groups())
    standalone = bool(assigns) and len(assigns) == len(words)
    bind = standalone and _unconditional(ctx, before, after)
    for name, plus, value in assigns:
        value = _substitute(value, ctx["vars"])
        if bind and not plus and (value == "$!" or not any(ch in value for ch in "$`")):
            ctx["vars"][name] = value
        else:
            ctx["vars"].pop(name, None)
    program, args, _ = _command_head(words[len(assigns):])
    if program in _VAR_WRITERS or program == "printf" and "-v" in args:
        for word in args:
            match = _NAME_WORD_RE.match(word)
            if match:
                ctx["vars"].pop(match.group(1), None)
    return standalone


def _inner_substitutions(text, cfg):
    """Texts of the backtick and ``$( )`` substitutions in ``text``. The
    destructive reading (``shell_reading``) pairs a ``$( )`` as the shell
    does: parentheses inside quotes, and a ``$( )`` inside double quotes
    within it, do not end it; one left open runs to the end of the text.
    Each scan draws its length from the decision's work (``_charge``)."""
    if not cfg.get("shell_reading"):
        return [m.group(1) or m.group(2) or "" for m in _INNER_SUBST_RE.finditer(text)]
    out = re.findall(r"`([^`]*)`", text)
    start = text.find("$(")
    while start >= 0:
        end = _substitution_end(text, start + 2)
        _charge(cfg, end - start)
        out.append(text[start + 2:end])
        start = text.find("$(", start + 2)
    return out


def _substitution_end(text, i):
    """Index of the ``)`` that closes a ``$(`` whose text starts at ``i``; a
    ``$( )`` inside double quotes within it is skipped whole (a stack, not
    recursion: the nesting is as deep as the text is long)."""
    depth, quote, n, outer = 1, None, len(text), []
    while i < n:
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote == '"' and text.startswith("$(", i):
            outer.append((depth, quote))
            depth, quote = 1, None
            i += 2
            continue
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if not depth:
                if not outer:
                    return i
                depth, quote = outer.pop()
        i += 1
    return n


def _walk(script, cfg, ctx):
    hits, function, shell = [], None, cfg.get("shell_reading")
    for tokens, before, after in _segments_meta(script, shell, lexable=shell):
        # The destructive reading: what the previous command wrote into a pipe
        # into this one; a group, subshell or loop before the pipe: not visible.
        piped = (ctx.pop("pipe_in", None) or (None, None)) if shell and before.split()[-1:] in (["|"], ["|&"]) else None
        ctx.pop("pipe_in", None)
        popped = []
        if shell:
            # One body per operator, taken before any branch below skips the
            # segment; a body whose holder is not read here is left to
            # ``_heredoc_fallback_hits``.
            operators = sum(len((_SHELL_HEREDOC_RE if shell else _HEREDOC_RE).findall(t))
                            for t in tokens if not t.startswith("<<<")) + sum(
                1 for t in tokens[:-1] if t in ("<<", "<<-"))
            popped = [ctx["heredoc_bodies"].pop(0) for _ in range(min(operators, len(ctx["heredoc_bodies"])))]
            if popped:
                ctx["stdin_body"] = popped[0][1]
                target = _redirect_target(tokens)
                key = target and _sql_key(_substitute(target, ctx["vars"]), ctx)
                if key:
                    cfg["sql_files"][key] = popped[0][1]
        if "|" not in before and not popped:
            ctx["stdin_body"] = None  # a heredoc reaches the next command only through a pipe
        _scope(before, ctx)
        _chain_step(ctx, before)
        for i, word in enumerate(tokens):
            if word in _BLOCK_OPEN:
                ctx["block"] += 1
            if word in ("for", "select"):
                ctx["vars"].pop(tokens[i + 1] if i + 1 < len(tokens) else "", None)
            if word not in _KEYWORDS:
                break
        if tokens[0] in _BLOCK_CLOSE:
            ctx["block"] = max(0, ctx["block"] - 1)
            continue
        if function and "{" in before:
            name, function = function, None
            if _command_head(tokens)[0] == "kubectl" and "$@" in tokens:
                # A kubectl wrapper ``k(){ kubectl --context X "$@"; }``: the
                # definition runs nothing; each call is classed as kubectl.
                cfg["functions"][name] = tokens[:tokens.index("$@")]
                continue
        if len(tokens) == 1 and after.replace(" ", "").startswith("()"):
            function = tokens[0]
            ctx["defined"].add(function)
            continue
        if tokens[:1] == ["function"] and len(tokens) == 2:
            function = tokens[1]
            ctx["defined"].add(function)
            continue
        if tokens[0] in cfg["functions"]:
            tokens = cfg["functions"][tokens[0]] + tokens[1:]
        # A quoted substitution runs here, with the directory and variables
        # of this point (an unquoted one is split into segments).
        for inner in _inner_substitutions(" ".join(tokens), cfg):
            hits.extend(_classify_text(inner, cfg, ctx["depth"] + 1, ctx["dir"], dict(ctx["vars"]), ctx["cd_seen"], guess=True))
        if _bind(tokens, ctx, before, after):
            continue
        if not shell and any(t.startswith("<<") and not t.startswith("<<<") for t in tokens):
            # The next heredoc body in order is what a `> file` redirect here writes.
            body = ctx["heredoc_bodies"].pop(0) if ctx.get("heredoc_bodies") else None
            ctx["stdin_body"] = body
            target = _redirect_target(tokens)
            key = target and body is not None and _sql_key(_substitute(target, ctx["vars"]), ctx)
            if key:
                cfg["sql_files"][key] = body
        quoted_operator = any(" " in t and (_SHELL_HEREDOC_RE if shell else _HEREDOC_RE).search(t) for t in tokens)
        if shell:
            # ``0< file`` is ``< file``: the client's stdin redirect, read as one;
            # one written before the command is read like one written after it.
            tokens = [re.sub(r"^0<(?![<&])", "<", t) for t in _heredoc_free(tokens)]
            lead = 0
            while lead < len(tokens) and (tokens[lead] == "<" or re.match(r"^<[^<&]", tokens[lead])):
                lead += 2 if tokens[lead] == "<" else 1
            tokens = tokens[lead:] + tokens[:lead]
        # A bound value with whitespace splits into words, as an unquoted
        # expansion does (for a quoted one each word is then judged alone).
        words, raw = [], []
        for t in tokens:
            value = _substitute(t, ctx["vars"])
            split = value.split() if value != t and not any(c.isspace() for c in t) else [value]
            words.extend(split)
            raw.extend([t] * len(split))
        ctx.update(raw=raw, before=before, after=after, stdin_fed=piped is not None or bool(popped))
        hits.extend(_classify_tokens(words, cfg, ctx))
        if piped is not None:
            hits.extend(_stdin_hits(words, piped[0], piped[1], cfg, ctx["depth"], ctx["dir"], True) or [])
        program, args, _ = _shell_head(words) if shell else ("", [], False)
        if program and program not in ctx["defined"] and not quoted_operator:
            for index, body, quoted in popped:
                ctx["heredoc_read"].add(index)
                hits.extend(_stdin_hits(words, body, _heredoc_sql(body, quoted, ctx), cfg, ctx["depth"], ctx["dir"]) or [])
        if shell and after.split()[:1] in (["|"], ["|&"]):
            # ``cat`` with no file passes its heredoc on: a shell reads it, SQL not visible.
            passes = popped and program == "cat" and not _path_args(args)
            ctx["pipe_in"] = (popped[0][1], _heredoc_sql(popped[0][1], popped[0][2], ctx)) if passes \
                else _pipe_output(words, ctx)
    return hits


# The destructive reading's work for one decision, in characters handed to its
# readers: every text classed (the command, a body, a substitution, a nested
# script, each plus ``_READING_WORK``), every body left open and every
# substitution cut out, and the words brace expansion adds. A body or substitution left
# open runs to the end of the text and is read again by what holds it, so a short
# text can cost its length to a high power. Sized from the gate's input limit, not
# the stored commands: the largest command it reads (``command_max_bytes``, 65,536)
# times the deepest ordinary re-read of one text (4: a script held by ``ssh h bash``),
# rounded up; see decisions/destructive-gate-threat-model-is-agent-mistakes.md.
_WORK_BUDGET = 300000
# A reading's fixed cost (lexing setup, scans, context) in characters of text:
# measured 100 us per reading, at 0.9 us per character of a stored command.
_READING_WORK = 128
_OUT_OF_WORK = ("the hook's reading of this command exceeds its work budget, so what it runs is not known; put the"
                " script in a file and run that file in a separate Bash call")


class OutOfWork(Exception):
    """The destructive reading of a command exceeded ``_WORK_BUDGET``."""

    reason = _OUT_OF_WORK


def _charge(cfg, chars):
    """Draw ``chars`` from the decision's work; past ``_WORK_BUDGET`` the
    reading stops (``_destructive_decision`` denies)."""
    cfg["work"] = cfg.get("work", 0) + chars
    if cfg["work"] > _WORK_BUDGET:
        raise OutOfWork


# What a SQL client reads on stdin (the destructive reading): the text itself,
# None when not visible, or the list of file keys it is sent (read by the hook).
_STDIN_PATHS = frozenset({"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"})
_REWRITTEN_HIT = ("approval", "SQL from a file this command also names elsewhere: the text the client will read is not"
                  " known; write the file in one Bash call and run the client in the next")
_UNREAD_STDIN_HIT = ("approval", "SQL on the client's stdin is not visible; pass the SQL as a literal heredoc attached to"
                     " the client")
# A quote left open as the hook reads the command text (``_lex_scan``): the
# shell either rejects the text or pairs its quotes by a construct the scan
# does not model, so what follows the quote is not known.
_UNPAIRED_HIT = ("approval", "the hook cannot pair the quotes of this command, so what it runs is not known; put the"
                 " quoted text in a file or a quoted heredoc")
# Hits that name their own remedy: no plan-script suffix (``_command_decision``).
_OWN_REMEDY = frozenset({_REWRITTEN_HIT[1], _UNREAD_STDIN_HIT[1], _UNPAIRED_HIT[1], _OUT_OF_WORK})


def _heredoc_sql(body, quoted, ctx):
    """The SQL source a heredoc body is: the body when literal (quoted
    delimiter, or no expansion in it), the file a body of exactly
    ``$(cat <path>)`` / ``$(< <path>)`` sends, else None (not visible)."""
    m = None if quoted else _CAT_BODY_RE.match(body)
    if m:
        return [(_sql_key(m.group(1) or m.group(2), ctx), m.group(1) or m.group(2))]
    return body if quoted or not re.search(r"[$`]", body) else None


def _pipe_output(tokens, ctx):
    """What ``tokens`` writes into a pipe, as (shell text, SQL source): one
    ``echo`` / ``printf`` its literal words as written; ``cat <literal paths>``
    the files; anything else (None, None), not visible."""
    program, args, _ = _shell_head(tokens)
    if program in ("echo", "printf"):
        while program == "echo" and args and re.match(r"^-[neE]+$", args[0]):
            args = args[1:]
        # As written, escapes and conversions blanked (not decoded).
        text = re.sub(r"\\[nt]|%[-0-9.]*[sdbq]", " ", " ".join(args))
        return (None, None) if args[:1] == ["-v"] or re.search(r"[$`]", text) else (text, text)
    paths = _path_args(args)
    if program == "cat" and paths and len(paths) == len(args) and not _STDIN_PATHS & set(paths):
        return None, [(_sql_key(p, ctx), p) for p in paths]
    return None, None


def _stdin_sql(sql, cfg):
    """(SQL text, hits) for a stdin source (see ``_STDIN_PATHS``): files are
    registered for the hook to read; one the command names elsewhere asks."""
    if not isinstance(sql, list):
        return sql, []
    cfg["sql_paths"].extend(k for k, _ in sql if k)
    texts = [cfg["sql_files"].get(k) if k else None for k, _ in sql]
    named = any(_named_elsewhere(literal, cfg) for _, literal in sql)
    return (None if None in texts else "\n".join(texts)), [_REWRITTEN_HIT] if named else []


def _named_elsewhere(path, cfg):
    """True when the command text names the literal ``path`` as a word more
    than once: a write by that spelling (redirect, tee, cp, sed -i, an
    interpreter) may change the text between the hook's read and the
    client's. Another spelling of the same file is a known gap."""
    edge = r"""[\s;&|()<>'"=`]"""
    found = re.findall(r"(?:^|(?<=" + edge + "))" + re.escape(path) + "(?=$|" + edge + ")", cfg["command_text"])
    return len(found) > 1



def _quoted_positions(text):
    """Indexes of characters inside single or double quotes."""
    quoted, quote, escape = set(), None, False
    for i, ch in enumerate(text):
        if escape:
            escape = False
        elif ch == "\\" and quote != "'":
            escape = True
        elif quote and ch == quote:
            quote = None
        elif not quote and ch in "'\"":
            quote = ch
        elif quote:
            quoted.add(i)
    return quoted


def _expand_brace_lists(script, cfg=None):
    """Expand comma braces the shell expands (outside quotes; in the
    destructive reading, ``cfg`` given, also not escaped: ``"\\{0,200\\}"`` is
    a grep bound, and the words each pass adds draw from the decision's work)."""
    shell = cfg is not None
    for _ in range(8):
        quoted = _quoted_positions(script)
        expanded = (_SHELL_BRACE_LIST_RE if shell else _BRACE_LIST_RE).sub(
            lambda m: m.group(0) if m.start(2) - 1 in quoted or shell and script[m.start(2) - 2:m.start(2) - 1] == "\\"
            else " ".join(m.group(1) + alt + m.group(3) for alt in m.group(2).split(",")),
            script,
        )
        if expanded == script:
            return script
        if shell:
            _charge(cfg, len(expanded) - len(script))
        script = expanded
    return script


def _classify_text(command, cfg, depth=0, dir_="", variables=None, cd_seen=False, guess=False):
    """``dir_`` is the working directory the text starts in (see ``_new_ctx``);
    ``cd_seen``: a cd already ran, so relative prefixes no longer count.
    ``guess``: the text is a guess at what a shell runs, not a text known to
    be shell syntax: a substitution cut out by ``_INNER_SUBST_RE`` (which
    pairs no quotes, so a backtick inside quotes cuts mid-word) or a heredoc
    body ``_heredoc_hits`` gives to a shell because some segment of its
    opening line is one. A quote such a text leaves open does not ask; the
    quotes of the text it comes from are judged where that text is read.
    ``cfg["shell_reading"]`` (the destructive decision) reads the text as the
    shell does (``_lexable``, ``_shell_heredocs``) and classes what each
    command reads on stdin (``_stdin_hits``) on top of the 3814e3e reading."""
    if depth > 3:
        return [("impossible", "command nesting too deep to classify")]
    shell = cfg.get("shell_reading")
    if shell:
        _charge(cfg, len(command) + _READING_WORK)
        command = command.replace(_KEPT_OPERATOR, "<<")
    ctx = _new_ctx(dir_, depth, command, variables)
    ctx.update(cd_seen=cd_seen, defined=set(), heredoc_read=set())
    if shell:
        script, heredocs = _shell_heredocs(command, cfg)
        ctx["heredoc_bodies"] = [(i, body, quoted) for i, (_, body, quoted, done) in enumerate(heredocs) if done]
        # A comment does not continue onto the next line: its backslashes go first.
        script, open_quote = _lex_scan(script)
        script = (script + ("'" if open_quote == "$" else open_quote or "")).replace("\\\n", " ")
    else:
        open_quote = None
        script, heredocs = _split_heredocs(command)
        ctx["heredoc_bodies"] = [body for _, body, _ in heredocs]
        script = script.replace("\\\n", " ")
    script = _MKTEMP_RE.sub(lambda m: m.group(1) + "=" + _temp_prefixes()[0] + "mktemp", script)
    script = _BRACED_VAR_RE.sub(lambda m: "$" + m.group(1) + "\x01", script)
    expanded = _expand_brace_lists(script, cfg if shell else None)
    if shell and expanded != script and not open_quote:
        try:
            _lex(expanded)
        except ValueError:
            open_quote = "'"
    script = expanded
    hits = _walk(script, cfg, ctx) + ([_UNPAIRED_HIT] if shell and open_quote and not guess else [])
    # Heredoc shells start where the command started unless a cd ran
    # somewhere in it: which cd applies to them is not tracked.
    inner_dir = dir_ if not ctx["cd_seen"] else None
    for index, (line, body, quoted, *_) in enumerate(heredocs):
        if not quoted:
            for inner in _inner_substitutions(body, cfg):
                hits.extend(_classify_text(inner, cfg, depth + 1, inner_dir, guess=True))
        hits.extend(_heredoc_hits(line, body, cfg, depth, inner_dir))
        if shell and index not in ctx["heredoc_read"]:
            hits.extend(_heredoc_fallback_hits(line, body, cfg, depth, inner_dir))
    return hits


def _split_heredocs(command):
    """(script without heredoc bodies, [(opening line, body, delimiter quoted)])."""
    lines = command.split("\n")
    script, heredocs, i = [], [], 0
    while i < len(lines):
        line = lines[i]
        script.append(line)
        i += 1
        for m in _HEREDOC_RE.finditer(line):
            body = []
            while i < len(lines) and lines[i].strip() != m.group(2):
                body.append(lines[i])
                i += 1
            i += 1
            heredocs.append((line, "\n".join(body), bool(m.group(1))))
    return "\n".join(script), heredocs


# A heredoc operator ``_shell_heredocs`` keeps inside a quoted word: not an
# operator of this text (no body is taken for it), ``<<`` again when the word
# is read as a script of its own.
_KEPT_OPERATOR = "\x02\x02"


def _shell_heredocs(command, cfg):
    """``_split_heredocs`` as the shell reads it (the destructive reading), as
    (script, [(opening line, body, delimiter quoted, terminated)]); each body
    draws its length from the decision's work (``_charge``). The opening line includes the
    lines it continues with a trailing backslash, and the bodies start after
    the last of them; a body ends on the line that is exactly its delimiter
    (``<<-``: after leading tabs). An operator with no terminator line is read
    both ways: its line keeps the lines after it as commands (outside quotes
    the operator is blanked; inside a quoted word, ``sh -c "psql <<'SQL' ..."``,
    it is kept, marked ``_KEPT_OPERATOR``, for the nested reading of that
    word), and the rest of the text is its body, as 3814e3e read it."""
    lines = command.split("\n")
    quoted, starts = _quoted_positions(command), [0]
    exact, tabbed = {}, {}
    for k, one in enumerate(lines):
        starts.append(starts[-1] + len(one) + 1)
        exact.setdefault(one, []).append(k)
        tabbed.setdefault(one.lstrip("\t"), []).append(k)
    script, heredocs, i = [], [], 0
    while i < len(lines):
        first = i
        while i < len(lines) - 1 and lines[i].endswith("\\"):
            i += 1
        i += 1
        opening = " ".join(one[:-1] if one.endswith("\\") else one for one in lines[first:i])
        for k in range(first, min(i, len(lines))):
            line = lines[k]
            for m in _SHELL_HEREDOC_RE.finditer(lines[k]):
                found = (tabbed if m.group(0).startswith("<<-") else exact).get(m.group(2), [])
                at = bisect.bisect_left(found, i)
                if at < len(found):
                    end = found[at]
                    heredocs.append((opening, "\n".join(lines[i:end]), bool(m.group(1)), True))
                    i = end + 1
                    continue
                _charge(cfg, max(0, len(command) - starts[min(i, len(lines))]))
                heredocs.append((opening, command[starts[i]:] if i < len(lines) else "", bool(m.group(1)), False))
                if starts[k] + m.start() in quoted:
                    line = line[:m.start()] + _KEPT_OPERATOR + line[m.start() + 2:]
                else:
                    # The delimiter word runs to the end of the glued word: a `#` glued to it starts
                    # no comment once the operator is blanked.
                    end = m.end() + len(re.match(r"""[^\s;&|()<>'"\\]*""", line[m.end():]).group(0))
                    line = line[:m.start()] + " " * (end - m.start()) + line[end:]
            script.append(line)
    return "\n".join(script), heredocs


def _heredoc_hits(line, body, cfg, depth, dir_):
    """A heredoc body is data unless it feeds a shell, an interpreter, a remote
    shell or a SQL client; then it is classed as what that head runs. Every
    segment of the opening line counts: ``cat <<EOF | bash`` feeds bash."""
    for tokens in _shell_segments(line):
        program, args, _ = _command_head(tokens)
        if program == "kubectl" and "exec" in args or program == "docker" and "exec" in args:
            program = "ssh"
        if program in _SHELLS:
            return _classify_text(body, cfg, depth + 1, dir_, guess=True)
        if program == "ssh":
            return _classify_text(body, cfg, depth + 1, None, None, True, guess=True)
        if _INLINE_INTERPRETER_RE.match(program) and _inline_code_hits(program, body):
            return _inline_code_hits(program, body)
        if program in cfg["sql_clients"]:
            return _client_sql_hits(program, args, [None] * len(_sql_file_args(args)) + [body], cfg, depth)
    return []


def _heredoc_fallback_hits(line, body, cfg, depth, dir_):
    """A heredoc whose holder the walk does not read (a subshell, a group, a
    loop or a function fed, an operator inside quotes): the first command of
    its opening line that reads stdin reads it, its SQL not visible."""
    for tokens in _shell_segments(line, True):
        found = _stdin_hits(tokens, body, None, cfg, depth, dir_)
        if found is not None:
            return found
    return []


def _heredoc_free(tokens):
    """``tokens`` without heredoc operators; a word glued before one stays (``psql<<SQL`` -> ``psql``)."""
    out = []
    for tok in tokens:
        m = None if tok.startswith("<<<") or " " in tok else _SHELL_HEREDOC_RE.search(tok)
        if m is None:
            out.append(tok)
        elif tok[:m.start()]:
            out.append(tok[:m.start()])
    return out


def _stdin_hits(tokens, text, sql, cfg, depth, dir_, piped=False):
    """Hits of what the command ``tokens`` reads on stdin, None when it reads
    it as data: ``text`` as a shell or interpreter reads it (None: not
    visible), ``sql`` as a SQL client does (see ``_STDIN_PATHS``). A carrier
    or ``sh -c`` passes stdin to the command it runs. A heredoc feeds a shell
    or a carrier's remote shell whatever its arguments; a pipe (``piped``)
    feeds a shell only when it has no script, an interpreter only when it has
    no script file, a SQL client only when it has no query or file of its own
    or reads ``-f -`` / ``-f /dev/stdin``."""
    program, args, _ = _shell_head(_heredoc_free(tokens))
    carried = _carried(program, args) if program in ("kubectl", "docker", "ssh") else None
    if carried is not None:
        reads = text is not None and not (piped and carried)
        hits = _classify_text(text, cfg, depth + 1, None, None, True) if reads else []
        inner = _path_args_keep_flags(carried)
    elif program in _SHELLS or program == "su":
        flag = next((a for a in args if re.match(r"^-[a-z]*c[a-z]*$", a)), None)
        reads = text is not None and not (piped and (flag or program != "su" and _path_args(args)))
        hits = _classify_text(text, cfg, depth + 1, dir_) if reads else []
        inner = args[args.index(flag) + 1:args.index(flag) + 2] if flag else []
    elif _INLINE_INTERPRETER_RE.match(program):
        if text is None or piped and _path_args(args) not in ([], ["-"]):
            return None
        return _inline_code_hits(program, text) or None
    elif program in cfg["sql_clients"]:
        paths = _sql_file_args(args)
        aliased = [p in _STDIN_PATHS for p in paths]
        if piped and not any(aliased) and _sql_texts(program, args, [None] * len(paths)):
            return None
        text, own = _stdin_sql(sql, cfg)
        files = [text if a else None for a in aliased] + ([] if any(aliased) else [text])
        found = _client_sql_hits(program, args, files, cfg, depth, own)
        # Stdin from a source that is no file (a generator, an expanding heredoc): its own remedy.
        return [_UNREAD_STDIN_HIT if sql is None and "statements are not visible" in h[1] else h for h in found]
    else:
        return None
    for segment in _shell_segments(inner[0], True) if len(inner) == 1 else [inner] if inner else []:
        hits.extend(_stdin_hits(segment, text, sql, cfg, depth, None, piped) or [])
    return hits


_DECISION = {"ours": "allow", "approval": "ask", "impossible": "deny", "privileged": "deny"}
_SEVERITY = {"ours": 1, "approval": 2, "impossible": 3, "privileged": 3}


def _plan_decision(path, marker_hash, agent_type, plan_text, plan_hash, cfg, pin_facts=None, params=None, cwd=""):
    def deny(reason):
        return {"decision": "deny", "class": "approval", "owner": "form_refused", "reason": reason}

    if agent_type:
        return deny(_SUBAGENT_PLAN_DENY)
    if not path.startswith(("/", "~/")):
        return deny("plan path must be absolute")
    if plan_text is None:
        return deny("plan file " + path + " is missing or unreadable")
    if (plan_hash or "").lower() != marker_hash:
        return deny("plan hash mismatch: rewrite the marker after editing the plan")
    lines = plan_text.splitlines()
    headers = {}
    for header in _PLAN_HEADERS:
        found = [l for l in lines if l.strip().lower().startswith(header)]
        if not found:
            return deny(
                "plan header line `" + header + " ...` is missing; required: "
                + " ".join(_PLAN_HEADERS) + ("; " + _IRREVERSIBLE_RULE if header == _IRREVERSIBLE_HEADER else "")
            )
        if header == _IRREVERSIBLE_HEADER and len(found) > 1:
            return deny("plan holds %d `%s` lines: keep one" % (len(found), _IRREVERSIBLE_HEADER))
        headers[header] = found[0].strip()
    refused = irreversible_refusal(plan_text)
    if refused:
        return dict(deny(refused), declared=headers[_IRREVERSIBLE_HEADER][len(_IRREVERSIBLE_HEADER):].strip())
    max_lines, max_bytes = int(cfg["plan_max_lines"]), int(cfg["plan_max_bytes"])
    if len(lines) > max_lines or len(plan_text.encode("utf-8")) > max_bytes:
        return deny(
            "plan is over %d lines or %d bytes: split the plan, or %s" % (max_lines, max_bytes, _PINNED_FORM)
        )
    pins = _plan_pins(plan_text)
    if pins:
        refusal, facts = _pinned_plan(plan_text, lines, pins, pin_facts or {})
        if refusal:
            return deny(refusal)
    else:
        facts = []
        for number, line in enumerate(lines, 1):
            if _PLAN_INDIRECT_RE.match(line):
                return deny(
                    "plan line %d runs another file: inline it, or %s; the hook reads only what the plan shows"
                    % (number, _PINNED_FORM)
                )
    pinned = [(p, pin_facts[p]["text"]) for p in plan_pinned_paths(plan_text)]
    needed, why = plan_requirement(plan_text, params, cwd, pinned)
    shown = "".join("Pinned run: " + f + "\n" for f in facts)
    if not needed:
        return {"decision": "allow", "class": "plan", "owner": "not_needed", "reason": "no owner approval needed: " + why,
                "facts": shown,
                "context": "Plan " + path + " ran without the owner (" + why + "): report its scope, count and undo"
                           " to the owner right after the run. " + _IRREVERSIBLE_RULE + ".\n" + shown}
    summary = "Destructive plan " + path + " | owner needed: " + why + " | " + " | ".join(
        headers[h] for h in _PLAN_HEADERS)
    if why.startswith(_DECLARED_WHY):
        summary += (" | If the declared effect is on data nothing reads or has a way back the plan states, the value"
                    " is `none` and the plan runs without the owner; otherwise ask the owner. " + _IRREVERSIBLE_RULE)
    return {"decision": "ask", "class": "approval", "owner": "requested",
            "reason": summary + "\n\n" + shown + plan_text, "facts": shown}


def irreversible_refusal(plan_text):
    """The form's refusal of a `# irreversible:` value that opens with the word `none` and goes on, else None.
    Such a value both says `none` and qualifies it; the agent answers the test instead of the owner."""
    declared = [l.strip()[len(_IRREVERSIBLE_HEADER):].strip() for l in plan_text.splitlines()
                if l.strip().lower().startswith(_IRREVERSIBLE_HEADER)]
    if len(declared) != 1 or not _NONE_QUALIFIED_RE.match(declared[0]):
        return None
    return ("`" + _IRREVERSIBLE_HEADER + " " + declared[0] + "` opens with `none` and qualifies it. Answer the test:"
            " does any effect with no way back touch something in use (something a client sees, an object or money"
            " at a vendor, a Secret value, data that code or people read), an effect that stays after the undo or an"
            " undo that can stop working included? If yes, the value names that effect and does not begin with the"
            " word `none`; the hook then asks the owner. If no, the value is exactly `none`. " + _IRREVERSIBLE_RULE)


def plan_requirement(plan_text, params=None, cwd="", pinned_texts=()):
    """(owner_needed, reason) for a plan the form accepts: the owner approves a plan whose
    `# irreversible:` value is not exactly `none`, and one where the floor sees an effect with no way
    back in the plan text or a pinned file's text (``pinned_texts``, (path, text) pairs): an
    `impossible` hit of the classifier other than a SQL drop or full delete (``_FLOOR_LEAVES``), a privileged hit, a quote
    the walk cannot pair, or a reading that runs out of work; every other plan runs at once."""
    lines = plan_text.splitlines()
    declared = [l.strip()[len(_IRREVERSIBLE_HEADER):].strip() for l in lines
                if l.strip().lower().startswith(_IRREVERSIBLE_HEADER)]
    if len(declared) != 1:
        return True, "the plan holds %d `%s` lines, not one" % (len(declared), _IRREVERSIBLE_HEADER)
    if declared[0].lower() != "none":
        return True, _DECLARED_WHY + declared[0]
    for where, text in [("", plan_text)] + [("pinned file %s: " % p, t) for p, t in pinned_texts]:
        try:
            hits = _classify_text(text, _decision_cfg(params, {}, text), 0, os.path.realpath(cwd) if cwd else "")
        except OutOfWork:
            return True, "floor: " + where + _OUT_OF_WORK
        for cls, reason in hits:
            if (cls in ("impossible", "privileged") and reason not in _FLOOR_LEAVES) or reason == _UNPAIRED_HIT[1]:
                return True, "floor: " + where + reason
    return False, "`" + _IRREVERSIBLE_HEADER + " none` and the hook sees no effect without undo"


def _plan_pins(plan_text):
    """{path: lowercase sha256} of the pin lines; None for a path pinned more than once."""
    pins = {}
    for m in filter(None, map(_PIN_RE.match, (plan_text or "").split("\n"))):
        pins[m.group(1)] = None if m.group(1) in pins else m.group(2).lower()
    return pins


def plan_pinned_paths(plan_text):
    """Paths a plan pins once and runs by the strict line: the files the hook observes.
    Empty for a plan without a pin, so such a plan costs no git call; in the order the plan runs them."""
    pins = _plan_pins(plan_text)
    runs = [m.group(1) for m in map(_PINNED_RUN_RE.match, (plan_text or "").split("\n")) if m]
    return [p for p in dict.fromkeys(runs) if pins.get(p)]


def _pinned_plan(plan_text, lines, pins, pin_facts):
    """(refusal, None) or (None, facts lines) for a plan holding a pin line. Such a plan holds
    only blank lines, comments, a strict-mode line and runs of pinned paths, so no line can
    open a quote, a continuation, a heredoc or a construct and each run line is a fresh command."""
    if _SHELL_UNSEEN_RE.search(plan_text):
        return ("a plan with a pin line holds CR, VT, FF, NUL, U+FFFD or another line break the shell"
                " does not see: save it as plain LF-separated UTF-8 text", None)
    twice = sorted(p for p, pin in pins.items() if pin is None)
    if twice:
        return "%s is pinned more than once: keep one `# pin:` line per file" % twice[0], None
    facts, ran = [], set()
    for number, line in enumerate(lines, 1):
        bare = line.strip(" \t")
        if not bare or bare.startswith("#") or bare in _STRICT_MODES:
            continue
        run = _PINNED_RUN_RE.match(line)
        if not run or run.group(1) not in pins:
            return ("plan line %d: a pinned plan holds only comments, a strict-mode line (%s) and pinned run"
                    " lines `bash /<abs path> [plain words]`; logic belongs in the pinned file"
                    % (number, ", ".join(sorted(_STRICT_MODES))), None)
        refusal, fact = _pin_verdict(run.group(1), pins[run.group(1)], pin_facts.get(run.group(1)))
        if refusal:
            return "plan line %d: %s" % (number, refusal), None
        facts.append(fact)
        ran.add(run.group(1))
    if not ran:
        return "the plan pins a file and runs none: add its line `bash /<abs path> [plain words]`", None
    unrun = sorted(set(pins) - ran)
    if unrun:
        return "%s is pinned and never run: run it or remove its pin line" % unrun[0], None
    return None, facts


def _pin_verdict(path, pin, facts):
    """(refusal, None) or (None, facts line) for one pinned run; ``facts`` are pin_read's values."""
    facts = facts or {"error": "git", "detail": "not observed"}
    if facts.get("error") == "unreadable":
        return ("pinned file %s cannot be read as a regular file within the size cap (%s): fix the path in the"
                " pin and run lines" % (path, facts["detail"]), None)
    if facts.get("error"):
        return ("git could not read the default branch for %s (%s): fix the repository (`git remote set-head"
                " origin --auto`) or retry" % (path, facts["detail"]), None)
    if facts["tree_mode"] not in ("100644", "100755") or facts["tree_blob"] != facts["file_blob"]:
        return ("pinned file %s differs from its version on the default branch %s at %s: the file must be"
                " tracked and merged on the default branch of its repository; fetch if it was merged after"
                " that tip" % (path, facts["branch"], facts["tip"][:12]), None)
    if facts["sha256"] != pin:
        return ("pin for %s says sha256=%s, the file has %s: rewrite the pin line" % (path, pin, facts["sha256"]),
                None)
    real = "" if facts["real_path"] == path else " (runs " + facts["real_path"] + ")"
    return None, "file %s%s | sha256 %s | repository %s | default branch %s at %s, committed %s" % (
        path, real, pin, facts["origin_url"], facts["branch"], facts["tip"], facts["tip_date"])


_APPROVALS_READERS = frozenset({"cat", "ls", "head", "tail", "stat", "test", "wc", "file", "grep", "rg"})


_APPROVE_LINE_RE = re.compile(r"^[ \t]*APPROVE[ \t]+([0-9a-fA-F]{64})[ \t]*$", re.IGNORECASE | re.MULTILINE)
_APPROVE_TOKEN_RE = re.compile(r"APPROVE\s+[0-9a-f]{64}(?![0-9a-f])", re.IGNORECASE)
_APPROVALS_DENY = {"decision": "deny", "class": "privileged",
                   "reason": "the approvals directory is written only by the owner's prompt"}


def approved_hashes(prompt):
    """Lowercase plan hashes the owner approves: each line that is exactly
    `APPROVE <64 hex>` (APPROVE case-insensitive, surrounding blanks allowed)."""
    return [h.lower() for h in _APPROVE_LINE_RE.findall(prompt or "")]


def _expand_home(path, home):
    return os.path.join(home, path[2:]) if path == "~" or path.startswith("~/") else path


def approvals_root(params, home):
    """Expanded, resolved approvals directory for ``home``."""
    return os.path.realpath(_expand_home(_merged_params(params)["destructive"]["approvals_dir"], home))


def _writes_approvals(command, cfg):
    """True when a token names the approvals dir (case-folded, normalized)
    outside a plain read, or the command carries an APPROVE line."""
    if _APPROVE_TOKEN_RE.search(command):
        return True
    name = os.path.basename(os.path.normpath(cfg["approvals_dir"])).casefold()
    hit = False
    for tokens in _shell_segments(command):
        if any(name in os.path.normpath(t).casefold().split("/") for t in tokens):
            if re.search(r"[<>]", command) or _command_head(tokens)[0] not in _APPROVALS_READERS:
                return True
            hit = True
    return hit and bool(re.search(r"[<>]", command))


def approval_path_decision(file_path, home, params=None):
    """deny when a file-tool path resolves under the approvals dir, else None.
    Compared case-folded: the volume may be case-insensitive."""
    root = approvals_root(params, home).casefold()
    target = os.path.realpath(_expand_home(file_path, home)).casefold()
    if target == root or target.startswith(root + os.sep):
        return dict(_APPROVALS_DENY)
    return None


_SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def session_id_ok(session_id):
    """True for a Claude Code session id (a UUID); a hand-piped hook payload
    carries another shape and neither logs nor reads or writes approvals."""
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.match(session_id))


_NO_WORKAROUND = ("\nDo not work around this refusal (other spellings, wrappers, eval, variables,"
                  " scripts): use the named tool or a plan.")


def destructive_decision(*args, **kwargs):
    """``_destructive_decision`` with every refusal ending in one line that
    tells the agent not to work around it: the gate catches mistakes, not a
    deliberate bypass."""
    result = _destructive_decision(*args, **kwargs)
    if result["decision"] == "deny" and result["reason"] not in _OWN_REMEDY:
        result = dict(result, reason=result["reason"] + _NO_WORKAROUND)
    return result


def _destructive_decision(
    command, agent_type, plan_text, plan_hash, params=None, permission_mode="",
    sql_file_texts=None, approved=False, cwd=None, pin_facts=None,
):
    """Class and permission decision for one Bash command.

    ``plan_text``/``plan_hash`` are the content and sha256 hex of the file the
    DESTRUCTIVE_PLAN marker names (None when there is no readable file). A
    plan the form accepts runs at once (class ``plan``, ``owner`` not_needed)
    unless ``plan_requirement`` says the owner approves it (class
    ``approval``, ``owner`` requested, or approved when ``approved``); a form
    refusal carries ``owner`` form_refused. ``permission_mode`` is the hook input field; whether a hook ``ask``
    prompts in bypassPermissions mode is undocumented, so there it becomes a
    deny unless ``destructive.ask_in_bypass``. ``sql_file_texts`` maps each
    path of ``sql_file_paths(command)`` to its text, None when unreadable.
    ``approved`` says whether the owner's prompt approved this plan hash in
    this session (plan-approval.py); an approved valid plan is allowed once.
    ``cwd`` is the hook input's working directory; relative operands resolve
    against it and the cd's the command runs. ``pin_facts`` maps each path of
    ``plan_pinned_paths(plan_text)`` to ``pin_read.observe``'s facts for it.
    A malformed params value raises.
    Returns {"decision": allow|ask|deny, "class", "reason"}, plus "owner" for a plan run.
    """
    cfg = _decision_cfg(params, sql_file_texts, command or "")
    if len((command or "").encode("utf-8", "surrogatepass")) > int(cfg["command_max_bytes"]):
        return {"decision": "deny", "class": "impossible",
                "reason": "command too long for the destructive gate"}
    if _writes_approvals(command or "", cfg):
        return dict(_APPROVALS_DENY)
    if _off_form_plan_launch(command or ""):
        return dict(_PLAN_FORM_DENY, reason=_SUBAGENT_PLAN_DENY) if agent_type else dict(_PLAN_FORM_DENY)
    marker = plan_marker(command)
    if marker:
        result = _plan_decision(marker[0], marker[1], agent_type, plan_text, plan_hash, cfg, pin_facts, params,
                                cwd or "")
        if result["decision"] == "ask" and approved:
            return {"decision": "allow", "class": "approval", "owner": "approved",
                    "reason": "plan " + marker[1][:12] + " approved by owner"}
        if result["decision"] == "ask" and permission_mode == "bypassPermissions" and not cfg["ask_in_bypass"]:
            return {"decision": "deny", "class": "approval", "owner": "requested", "reason": (
                result["reason"].split("\n", 1)[0] + "\nthis session cannot prompt; give the owner the plan path "
                + marker[0] + " to read and ask them to reply with the line: APPROVE " + marker[1] + "\n"
                + result["facts"] + "then run the same command again; the approval is spent when this"
                " gate allows, before the other gates answer, so a background run carries its # OUTCOMES: line first"
            )}
    else:
        try:
            result = _command_decision(command or "", cfg, os.path.realpath(cwd) if cwd else "")
        except OutOfWork:
            result = {"decision": "deny", "class": "impossible", "reason": _OUT_OF_WORK}
        result["exec_targets"] = kubectl_exec_targets(command, params) if cfg.get("exec_targets") else []
    if (
        result["decision"] == "ask"
        and permission_mode == "bypassPermissions"
        and not cfg["ask_in_bypass"]
    ):
        if result["reason"] in _OWN_REMEDY:
            return dict(result, decision="deny")
        return {"decision": "deny", "class": result["class"], "reason": (
            result["reason"] + "; this session runs in bypass mode and cannot prompt "
            "(destructive.ask_in_bypass=false): write a plan (" + _PLAN_HEADER_LIST + ") and run it from the main"
            " session; ask the owner for the line APPROVE <sha256> only when the hook says the plan needs the owner"
        )}
    return result


def _decision_cfg(params, sql_file_texts, shell_command=None):
    """``shell_command``: the command the destructive decision reads as the
    shell does (``shell_reading``, see ``_classify_text``); every other caller
    keeps the reading its gate was measured on."""
    cfg = dict(_merged_params(params)["destructive"])
    cfg.update(
        sql_files=dict(sql_file_texts or {}), sql_paths=[], functions={},
        shell_reading=shell_command is not None, command_text=shell_command or "",
        ours_paths=list(cfg["ours_paths"]) + _temp_prefixes() + [
            os.path.realpath(os.path.expanduser(p)) + "/"
            for p in cfg["ours_paths"] if p.startswith(("/", "~"))
        ],
    )
    return cfg


def _command_decision(command, cfg, cwd):
    found = _classify_text(command, cfg, 0, cwd)
    if not found:
        return {"decision": "allow", "class": "none", "reason": ""}
    cls, reason = max(found, key=lambda hit: _SEVERITY[hit[0]])
    if cls == "approval" and reason not in _OWN_REMEDY:
        reason += ": batch it into a plan script (" + _PLAN_HEADER_LIST + ") run from the main session"
    elif cls == "impossible":
        reason += ("; if the step is needed, write a plan script stating exactly what it does, its way back if"
                   " it has one, or the read that showed nothing reads the object"
                   " (" + _PLAN_HEADER_LIST + "), and run it from the main session as"
                   " bash <plan>  # DESTRUCTIVE_PLAN sha256=<hex>; " + _IRREVERSIBLE_RULE + ". Run the plan first:"
                   " the hook decides whether the owner approves it, and only when it says so give the owner its"
                   " path and ask for the line APPROVE <sha256> where the session cannot prompt")
    return {"decision": _DECISION[cls], "class": cls, "reason": reason}


# --- Loop-cost gate -----------------------------------------------------------
# Pure policy behind hooks/loop-cost-gate.py. The journal is one JSONL file per
# repository; rows are dicts {ts (ISO UTC), duration_ms, agent_type, key} for
# a long command, plus {ack, command} on an acknowledgement row (duration 0).

# Tools that run the command after `--`: the destructive gate classes that command, loop-cost keys on it.
_WRAPPER_TOOLS = ("check-run", "wait-for", "secretctl")
# Heads that never carry a command's wait: navigation, shell builtins and the
# small file and text tools that edit or inspect around the real run.
_LOOP_SKIP_HEADS = frozenset({
    "cd", "pushd", "popd", "export", "source", ".", "set", "unset", "true", "false",
    "echo", "printf", "grep", "rg", "tee", "cat", "sed", "awk", "ls", "mv", "cp",
    "rm", "mkdir", "touch", "ln", "test", "[", "date", "sleep", "kill", "wait",
    "pgrep", "ps", "paste",
})
# Wrappers that run the next command unchanged: dropped with their options and
# a duration or count argument (`timeout 600`, `nice -n 5`, `sudo -u x`).
_LOOP_RUNNERS = frozenset({"timeout", "gtimeout", "nice", "caffeinate", "sudo", "xargs", "env", "stdbuf"})
_LOOP_RUNNER_VALUE_OPTIONS = frozenset({"-n", "-u", "-g", "-s", "-k", "-I", "-P", "-L", "-d", "-w"})
_LOOP_RUNNER_ARG = re.compile(r"^[0-9.]+[smhd]?$")
_LOOP_PROGRAM = re.compile(r"^[A-Za-z0-9_.][A-Za-z0-9_.+-]*$")
_LOOP_LETTER = re.compile(r"[A-Za-z]")
_LOOP_INNER = re.compile(r"""\b(?:ba|z|k)?sh\s+-l?c\s+('([^']*)'|"((?:[^"\\]|\\.)*)")""")
_LOOP_CD_TARGET = re.compile(r"""^\s*cd\s+("[^"]+"|'[^']+'|[^\s;|&]+)\s*(?:&&|;|\n)""")


def loop_cost_cd_target(command):
    """The directory of a leading ``cd <path> &&`` (quotes removed), else None."""
    match = _LOOP_CD_TARGET.match(command or "")
    if not match:
        return None
    return match.group(1).strip("\"'")


def _strip_comments(script):
    """``script`` without its shell comments: a ``#`` that starts a word outside
    quotes, up to the end of its line (a ``# LOOP_COST:`` reason is prose)."""
    out, quote, i, n = [], None, 0, len(script)
    while i < n:
        ch = script[i]
        if quote is None and ch == "#" and (i == 0 or script[i - 1] in " \t\n;&|()"):
            while i < n and script[i] != "\n":
                i += 1
            continue
        if ch == "\\" and quote != "'":
            out.append(script[i:i + 2])
            i += 2
            continue
        if ch in ("'", '"') and quote in (None, ch):
            quote = None if quote else ch
        out.append(ch)
        i += 1
    return "".join(out)


def _loop_unwrap_runners(tokens):
    for _ in range(4):
        while tokens and _ENV_ASSIGN.match(tokens[0]):
            tokens = tokens[1:]
        if not tokens or os.path.basename(tokens[0]) not in _LOOP_RUNNERS:
            return _unwrap(tokens)
        tokens = tokens[1:]
        while tokens and (tokens[0].startswith("-") or _ENV_ASSIGN.match(tokens[0])
                          or _LOOP_RUNNER_ARG.match(tokens[0])):
            tokens = tokens[2:] if tokens[0] in _LOOP_RUNNER_VALUE_OPTIONS else tokens[1:]
        tokens = _unwrap(tokens)
    return tokens


def _loop_heads(command, depth=0):
    heads = set()
    script = _strip_comments(_split_heredocs(command)[0])
    for seg in _segments(_strip_quotes(script)):
        if seg.split()[0] in ("for", "select"):
            continue
        tokens = _loop_unwrap_runners(_tokens_after_keywords(seg))
        if tokens and os.path.basename(tokens[0]) in _WRAPPER_TOOLS and "--" in tokens:
            tokens = _loop_unwrap_runners(_unwrap(tokens[tokens.index("--") + 1:]))
        prog = _program(tokens)
        if not prog or prog in _LOOP_SKIP_HEADS or prog in _NEUTRAL_TOOLS:
            continue
        if _LOOP_PROGRAM.match(prog) and _LOOP_LETTER.search(prog):
            heads.add(prog)
    if depth < 2:
        for match in _LOOP_INNER.finditer(script):
            heads |= _loop_heads(match.group(2) if match.group(2) is not None else match.group(3), depth + 1)
    return heads


def command_identity(command):
    """Identity of a command for the loop-cost gate: the basenames of the
    programs it runs once wrappers (``cd``, assignments, ``env``, ``time``,
    ``check-run --``, ``wait-for ... --``, interpreters with their flags, ``sh
    -c``), pipe filters and redirects are removed, sorted and joined by ``+``.
    An interpreter contributes the script it runs (``python3 -m x`` -> ``x``)."""
    return "+".join(sorted(_loop_heads(command or "")))


def _loop_ts(row):
    try:
        return datetime.datetime.fromisoformat(str(row.get("ts", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def loop_cost_live(rows, now, params=None):
    """The journal rows inside the window ending at ``now`` (epoch seconds)."""
    window = float(_merged_params(params)["loop_cost"]["window_seconds"])
    out = []
    for row in rows:
        ts = _loop_ts(row)
        if ts is not None and now - window <= ts <= now + 60:
            out.append(row)
    return out


def loop_cost_row(command, duration_ms, agent_type, now, params=None):
    """The journal row for one finished Bash command, or None when it ran
    shorter than ``long_command_min_seconds``. A wait (``wait-for``) is
    journaled with an empty key: its minutes count, it never forms a key."""
    p = _merged_params(params)["loop_cost"]
    if duration_ms is None or duration_ms < float(p["long_command_min_seconds"]) * 1000:
        return None
    key = "" if classify_command(command, params) == WAIT_FOR else command_identity(command)
    return {
        "ts": loop_cost_iso(now),
        "duration_ms": int(duration_ms),
        "agent_type": agent_type or "main",
        "key": key,
    }


def loop_cost_iso(now):
    return datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_LOOP_DENY_HEAD = (
    "Loop-cost gate: {key} ran long {runs} times for {total} min in this "
    "repository since its last acknowledgement; all long commands here took "
    "{window} min in the last {hours} h.\n"
    "Long commands by identity in the window (top 5 by total minutes):\n"
)
_LOOP_DENY_TAIL = (
    "Trigger: {trigger}.\n"
    "Before the next run, name the incremental form (resume from a saved point, "
    "the affected target only, one full run as the gate before merge) or why "
    "none exists, as a line `# LOOP_COST: <reason>` in the command; the reason "
    "is logged."
)


def _minutes(ms):
    return "%.0f" % (ms / 60000.0)


def loop_cost_reads_journal(command, params=None):
    """Whether a PreToolUse decision on ``command`` depends on the journal: an
    acknowledgement is written to it, a wait or a keyless command never is
    refused."""
    if override_marker(command, "LOOP_COST", params):
        return True
    return bool(command_identity(command)) and classify_command(command, params) != WAIT_FOR


def loop_cost_decision(rows, command, now, agent_type="", params=None):
    """Decide one Bash launch against the repository's loop-cost journal.

    ``rows`` are the journal rows, ``now`` epoch seconds. A wait, and a
    command whose identity never ran long in the window, pass. For an identity
    that did, deny when (a) all long rows of the repository (waits included)
    after the latest acknowledgement of any key sum to
    ``cumulative_budget_seconds`` and the key ran long ``cumulative_own_runs``
    times after its own latest acknowledgement, or (b) the key ran long
    ``repeat_count`` times after it. A ``# LOOP_COST: <reason>`` line returns
    ``override`` with the reason and the key; the caller journals it as an
    acknowledgement row, which restarts the pooled sum and that key's count."""
    reason = override_marker(command, "LOOP_COST", params)
    key = command_identity(command)
    if reason:
        return {"decision": "override", "reason": reason, "key": key}
    if not loop_cost_reads_journal(command, params):
        return {"decision": "allow"}
    p = _merged_params(params)["loop_cost"]
    live = sorted(loop_cost_live(rows, now, params), key=_loop_ts)
    long_rows = [r for r in live if not r.get("ack")]
    acks = [r for r in live if r.get("ack")]
    last_any_ack = max((_loop_ts(r) for r in acks), default=float("-inf"))
    last_ack = max((_loop_ts(r) for r in acks if r.get("key") == key), default=float("-inf"))
    since = [r for r in long_rows if r.get("key") == key and _loop_ts(r) > last_ack]
    pooled_ms = sum(int(r.get("duration_ms") or 0) for r in long_rows if _loop_ts(r) > last_any_ack)
    budget_ms = float(p["cumulative_budget_seconds"]) * 1000
    triggers = []
    if pooled_ms >= budget_ms and len(since) >= int(p["cumulative_own_runs"]):
        triggers.append(
            "%s min waited on long commands here since the last acknowledgement reached "
            "the budget of %s min, and %s ran long %d times" % (
                _minutes(pooled_ms), _minutes(budget_ms), key, len(since)))
    if len(since) >= int(p["repeat_count"]):
        triggers.append("%s ran long %d times" % (key, len(since)))
    if not triggers:
        return {"decision": "allow"}
    return {"decision": "deny", "reason": _loop_deny_text(
        key, since, long_rows, acks, triggers, agent_type, p)}


def _loop_deny_text(key, since, long_rows, acks, triggers, agent_type, p):
    folded = {}
    for row in long_rows:
        entry = folded.setdefault(row.get("key") or "(waits)", [0, 0, set()])
        entry[0] += 1
        entry[1] += int(row.get("duration_ms") or 0)
        entry[2].add(row.get("agent_type") or "main")
    lines = [
        "  %s: %d runs, avg %s min, total %s min, run by %s" % (
            k, n, _minutes(ms / n), _minutes(ms), ", ".join(sorted(types)))
        for k, (n, ms, types) in sorted(folded.items(), key=lambda kv: -kv[1][1])[:5]
    ]
    text = _LOOP_DENY_HEAD.format(
        key=key, runs=len(since),
        total=_minutes(sum(int(r.get("duration_ms") or 0) for r in since)),
        window=_minutes(sum(int(r.get("duration_ms") or 0) for r in long_rows)),
        hours="%g" % (float(p["window_seconds"]) / 3600),
    ) + "\n".join(lines) + "\n"
    if acks:
        text += "Prior acknowledgements in the window:\n" + "\n".join(
            '  "%s" (%s, %s)' % (a.get("ack"), a.get("key") or "-", a.get("ts")) for a in acks[-5:]
        ) + "\n"
    else:
        text += "Prior acknowledgements in the window: none\n"
    text += _LOOP_DENY_TAIL.format(trigger="; ".join(triggers))
    if agent_type:
        text += " Carry the reason into your reply's deviations."
    return text


# --- Headroom gate --------------------------------------------------------------
# Pure policy behind the headroom check in hooks/deny-destructive.py: before a
# process starts inside a pod (kubectl exec), the memory it adds is compared
# with the container's limit minus its working set. The facts are read by
# tools/headroom_read.py.

_QUANTITY_RE = re.compile(r"^(\d+(?:\.\d+)?)([KMGTE]i?|[kmgte])?$")
_QUANTITY_UNITS = {
    "": 1, "k": 1000, "K": 1000, "M": 1000 ** 2, "G": 1000 ** 3, "T": 1000 ** 4,
    "Ki": 1024, "Mi": 1024 ** 2, "Gi": 1024 ** 3, "Ti": 1024 ** 4, "m": 0.001,
}
_XMX_RE = re.compile(r"-Xmx(\d+)([kKmMgG]?)\b")
_JVM_ENV_RE = re.compile(r"(?:^|[\s'\"])(?:[A-Za-z_]*_HEAP_OPTS|JAVA_TOOL_OPTIONS|JVM_OPTS|_JAVA_OPTIONS)=")


def kube_quantity(text):
    """Bytes of a Kubernetes memory quantity (``1Gi``, ``896Mi``, ``1G``), None when unparsable."""
    match = _QUANTITY_RE.match((text or "").strip())
    if not match or (match.group(2) or "") not in _QUANTITY_UNITS:
        return None
    return int(float(match.group(1)) * _QUANTITY_UNITS[match.group(2) or ""])


def _exec_target(kube_args, pod_words, inner, stdin_body=None):
    pod = pod_words[0] if pod_words else ""
    return {
        "context": _flag_value(kube_args, "--context"),
        "kubeconfig": _flag_value(kube_args, "--kubeconfig"),
        "namespace": _flag_value(kube_args, "-n") or _flag_value(kube_args, "--namespace"),
        "pod": pod[4:] if pod.startswith("pod/") else pod,
        "container": _flag_value(kube_args, "-c") or _flag_value(kube_args, "--container"),
        "inner": list(inner),
        "stdin": stdin_body,
    }


def kubectl_exec_targets(command, params=None):
    """Every ``kubectl exec`` the destructive walk finds in a Bash command
    (wrappers, same-command functions and ``sh -c`` strings resolved): dicts
    {context, kubeconfig, namespace, pod, container, inner}."""
    cfg = _decision_cfg(params, {})
    _classify_text(command or "", cfg, 0, "")
    return cfg.get("exec_targets", [])


def _exec_runs(segments, stdin_body, inherited="", depth=0):
    """(program basename, heap text) per program the exec'd command runs. A
    shell is followed into its ``-c`` script or the heredoc fed to it; heap
    text is the env assignments before the program (those of enclosing
    shells included) plus, for ``java``, its arguments. Quoted text passed as
    an argument to another program is never read."""
    runs = []
    for tokens in segments:
        program, args, _ = _command_head(tokens)
        assigned = [t for t in tokens if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t)]
        if not program or program == "export":
            # A bare assignment or an export sets the env of the later segments.
            inherited = " ".join([inherited] + assigned)
            continue
        prefix = tokens[:len(tokens) - len(args) - 1]
        env = " ".join([inherited] + [t for t in prefix if t in assigned])
        if program in _SHELLS and depth < 3:
            flag = next((a for a in args if re.match(r"^-[a-z]*c[a-z]*$", a)), None)
            script = args[args.index(flag) + 1] if flag and args.index(flag) + 1 < len(args) else None
            if script is None and not flag:
                script = stdin_body
            if script:
                runs.extend(_exec_runs(_shell_segments(script), None, env, depth + 1))
                continue
        runs.append((program, env + (" " + " ".join(args) if program == "java" else "")))
    return runs


def headroom_adds(inner, params=None, stdin_body=None):
    """(bytes the exec'd process adds, what it is) or (None, why) when unknown.
    A JVM (a program matching jvm_launchers, or one started with a heap env
    assignment) adds its heap cap plus jvm_overhead_bytes; a JVM with no heap
    cap in the command inherits whatever the container's env sets, so its
    size is unknown. Any other process adds process_floor_bytes."""
    cfg = _merged_params(params)["headroom"]
    heaps = []
    for program, text in _exec_runs([list(inner)], stdin_body):
        if not (any(fnmatch.fnmatch(program, pat) for pat in cfg["jvm_launchers"]) or _JVM_ENV_RE.search(" " + text)):
            continue
        found = _XMX_RE.findall(text)
        if not found:
            return None, "a JVM (%s) with no heap cap (-Xmx) in the command" % program
        number, unit = found[-1]
        heaps.append(int(number) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[unit.lower()])
    if not heaps:
        return int(cfg["process_floor_bytes"]), "a process (floor)"
    heap = max(heaps)
    return heap + int(cfg["jvm_overhead_bytes"]), "a JVM, heap %s plus overhead %s" % (
        _mib(heap), _mib(int(cfg["jvm_overhead_bytes"])))


def _mib(n):
    return "%dMi" % round(n / 1024 ** 2)


_HEADROOM_ROUTES = (
    "Run it outside the pod: a throwaway client pod with its own memory limit "
    "(kubectl run --rm with resources), or a local client over a port-forward. "
    "If you have sized the process and it fits, add a line "
    "`# HEADROOM: limit <L> use <U> adds <A>` stating the container's limit, its working set and what the process adds."
)


def headroom_decision(target, adds, facts, params=None):
    """Decision for one exec target. ``adds`` is the pair from headroom_adds;
    ``facts`` is {limit, use, container, error} from the reads (None when the
    reads were skipped). Returns {decision: allow|deny, context, reason}:
    context is set only on unknown headroom and on a near miss."""
    cfg = _merged_params(params)["headroom"]
    name = "%s/%s" % (target["pod"], (facts or {}).get("container") or target.get("container") or "?")
    size, what = adds
    if size is None:
        return {"decision": "deny", "context": None, "target": name, "adds": None, "reason": (
            "headroom-gate: exec into %s starts %s; its memory is unknown (a JVM takes the heap the "
            "container's env sets, possibly the server's own). State the heap (-Xmx) in the command, or run "
            "outside the pod. %s" % (name, what, _HEADROOM_ROUTES))}
    if not facts or facts.get("error"):
        return {"decision": "allow", "reason": None, "context": "headroom unknown (%s): %s" % (
            (facts or {}).get("error") or "not read", name)}
    if facts.get("limit") is None:
        return {"decision": "allow", "reason": None,
                "context": "headroom unknown (no memory limit on %s)" % name}
    free = facts["limit"] - facts["use"]
    numbers = "limit %s, working set %s, free %s; %s adds ~%s" % (
        _mib(facts["limit"]), _mib(facts["use"]), _mib(free), what, _mib(size))
    if free < size:
        return {"decision": "deny", "context": None, "target": name, "limit": facts["limit"],
                "use": facts["use"], "adds": size, "reason": (
            "headroom-gate: exec into %s would exceed its memory limit and get the container OOM-killed: %s. %s"
            % (name, numbers, _HEADROOM_ROUTES))}
    if free < float(cfg["near_miss_factor"]) * size:
        return {"decision": "allow", "reason": None, "context": "headroom near miss on %s: %s" % (name, numbers)}
    return {"decision": "allow", "reason": None, "context": None}


def headroom_params(params=None):
    return _merged_params(params)["headroom"]


def headroom_acknowledged(command, params=None):
    return override_marker(command, "HEADROOM", params) is not None


def headroom_unreadable_pod(target):
    """Facts for a target the reads cannot resolve (``deploy/x``, a missing
    name), else None: the one owner of that rule."""
    if not target["pod"] or "/" in target["pod"]:
        return {"error": "exec %s not resolved to a pod" % (target["pod"] or "target")}
    return None


def headroom_error(exc):
    """The fail-open answer when the headroom check itself breaks."""
    return {"decision": "allow", "reason": None,
            "context": "headroom unknown (headroom check error: %s)" % type(exc).__name__}


def headroom_facts(target, pod_json, top_text):
    """{limit, use, container, error} from ``kubectl get pod -o json`` text and
    ``kubectl top pod --containers --no-headers`` text (either None when unread)."""
    unreadable = headroom_unreadable_pod(target)
    if unreadable:
        return unreadable
    try:
        pod = json.loads(pod_json)
        spec, meta = pod["spec"], pod.get("metadata") or {}
    except (TypeError, ValueError, KeyError):
        return {"error": "pod spec unreadable"}
    containers = spec.get("containers") or []
    name = target.get("container") or (meta.get("annotations") or {}).get(
        "kubectl.kubernetes.io/default-container") or (containers[0]["name"] if containers else "")
    match = [c for c in containers if c.get("name") == name]
    if not match:
        return {"error": "container %s not in pod" % name, "container": name}
    limit = kube_quantity(((match[0].get("resources") or {}).get("limits") or {}).get("memory"))
    if limit is None:
        return {"limit": None, "use": None, "container": name, "error": None}
    for line in (top_text or "").splitlines():
        cols = line.split()
        if len(cols) >= 4 and cols[1] == name:
            use = kube_quantity(cols[3])
            if use is not None:
                return {"limit": limit, "use": use, "container": name, "error": None}
    return {"error": "working set unreadable (metrics-server)", "container": name}


# Fixed first sentence of the background-watch block reason; the hook finds it
# in the transcript to know the session was already returned once.
BACKGROUND_WATCH_MARKER = "A background task of this session is open with no watch on it."

_BACKGROUND_WATCH_REASON = (
    BACKGROUND_WATCH_MARKER + " Task(s): {ids}. The harness notifies only when the whole "
    "command exits; a child that fails under `&` + `wait`, a stalled job or an hours-long "
    "run stays silent (measured: 48 of 286 such turn ends in 14 days ended with the owner "
    "back first, up to 20 h). Arm one Monitor on this run's terminal and failure lines in "
    "its own log (done, exit=, Traceback, gave up, process gone), timeout sized from the "
    "measured time of one unit, at most 60 min, re-armed on expiry while the job lives; "
    "or stop the task. Then start the goal's next independent item in this turn."
)


def background_watch_decision(facts):
    """Return the stop once when a background task is open at the stop and
    unwatched, and it was launched this turn or its last watch ended this turn.

    facts: one snapshot of transcript.background_watch_scan. A watch is a
    Monitor armed after the launch and not ended, or any CronCreate after the
    launch. A launch that only waits is its own event and is exempt. Only this
    hook's marker (``facts["prior_block_seen"]``) allows the second stop:
    ``stop_hook_active`` is set by any Stop hook's block (reply-lint)."""
    ids, waits = [], []
    turn_start = facts["turn_start"]
    for task, info in sorted(facts["tasks"].items()):
        if info["closed"]:
            continue
        if is_pure_wait(info["command"]):
            waits.append(task)
            continue
        launch = info["launch"]
        if any(c > launch for c in facts["crons"]):
            continue
        watches = [m for m in facts["monitors"].values() if m["armed"] > launch]
        if any(m["ended"] is None for m in watches):
            continue
        if launch >= turn_start or any(m["ended"] >= turn_start for m in watches):
            ids.append(task)
    if not ids or facts["prior_block_seen"]:
        return {"decision": "allow", "ids": ids, "waits": waits}
    return {
        "decision": "block",
        "ids": ids,
        "waits": waits,
        "reason": _BACKGROUND_WATCH_REASON.format(ids=", ".join(ids)),
    }


OPEN_QUESTION_PREFIX = "QUESTION:"


def open_question_path(home, session_id):
    """The file that pins a session's open owner questions, one per line; the
    hook writes it and the status line reads it."""
    return os.path.join(home, ".claude", "open-questions", session_id + ".md")


def question_pinned_while_working(pinned_text, facts):
    """True when the session's open-question file text (``pinned_text``) holds a question and its
    ``transcript.background_watch_scan`` snapshot ``facts`` shows live work: the same
    ``live_mechanisms`` or ``live_clocks`` test that keeps the pin at a Stop (CASE-80)."""
    return bool((pinned_text or "").strip() and facts and (live_mechanisms(facts) or live_clocks(facts)))


def question_line(tool, tool_input):
    """The pinned line of an owner-question notification: a PushNotification whose message starts with
    ``QUESTION:``, prefix stripped, whitespace folded to one line; None for any other call or an empty
    question. The one definition of "a pinned question" for the pin and the ask-after-pin gate."""
    message = tool_input.get("message") if isinstance(tool_input, dict) else None
    if tool != "PushNotification" or not isinstance(message, str) or not message.startswith(OPEN_QUESTION_PREFIX):
        return None
    return " ".join(message[len(OPEN_QUESTION_PREFIX):].split()) or None


def open_question_decision(payload, facts=None):
    """What a hook event does to the session's open-question file:
    ``("append", line)``, ``("clear", None)`` or ``("none", None)``.

    A main-session PostToolUse of PushNotification whose message starts with
    ``QUESTION:`` appends the message (prefix stripped, one line). PostToolUse
    of AskUserQuestion clears; so does UserPromptSubmit when the prompt is typed
    owner text (``chat_policy.typed_by_owner``) and Stop when the session has no
    live mechanism or clock. ``facts``: the last ``transcript.background_watch_scan``
    snapshot, or None when there is no transcript. Subagent events and a
    session id that is not a Claude Code UUID do nothing (CASE-80)."""
    import chat_policy  # pure, stdlib only; imported here so gate_policy keeps no import-time dependency

    none = ("none", None)
    if not isinstance(payload, dict) or is_delegate(payload) or not session_id_ok(payload.get("session_id")):
        return none
    event = payload.get("hook_event_name")
    if event == "PostToolUse":
        tool = payload.get("tool_name")
        if tool == "AskUserQuestion":
            return ("clear", None)
        line = question_line(tool, payload.get("tool_input"))
        return ("append", line) if line else none
    if event == "UserPromptSubmit":
        return ("clear", None) if chat_policy.typed_by_owner(payload.get("prompt"), facts) else none
    if event == "Stop":
        running = facts is not None and (live_mechanisms(facts) or live_clocks(facts))
        return none if running else ("clear", None)
    return none


_ASK_AFTER_PIN_REASON = (
    "Refused by ask-existing-gate (ask-after-pin rule): this session pinned an owner question with a `QUESTION:`"
    " notification and has run no tool call since, so this dialog would stop the session while work that does not"
    " need the answer may be left. Run that work first: the work every answer needs, then the work the recommended"
    " answer needs up to the point where a wrong guess stops being cheap to discard; open the dialog when none is"
    " left. If no work can run without the answer, call AskUserQuestion again with the clause"
    " `blocked: <why nothing can run without the answer>` added to `metadata.source` (clauses separated by `;`,"
    " the ones already there kept, e.g. `existing: n/a; blocked: ...`)."
)
# The harness's tool_result when the owner dismisses a dialog or rejects it with a comment; a hook refusal and
# a failed dialog start otherwise (stored main-session dialog results, read 2026-11-13; ORIGINS, CASE-80).
_OWNER_REJECTED = "The user doesn't want to proceed with this tool use."


def _reinvoked(entry):
    """The entry starts a new invocation of the session: a turn end, or a task notification delivered to it."""
    import transcript

    if entry.get("type") == "system":
        return entry.get("subtype") == "turn_duration"
    if entry.get("type") == "attachment":
        attachment = entry.get("attachment")
        return (isinstance(attachment, dict) and attachment.get("type") == "queued_command"
                and "<task-notification>" in str(attachment.get("prompt") or ""))
    return entry.get("type") == "user" and any(
        b.get("type") == "text" and "<task-notification>" in str(b.get("text") or "") for b in transcript.blocks_of(entry))


def ask_after_pin_decision(payload, pin_written, entries_from_end):
    """PreToolUse rule on AskUserQuestion: the refusal text, or None.

    ``pin_written``: the epoch mtime of the session's open-question file when it holds a pin, else None. The
    file is written by the `QUESTION:` push's PostToolUse, which ends before this call's PreToolUse starts;
    the transcript is not: the blocks of the assistant message being run are not on disk yet, so the decision
    reads only what was written after the pin. ``entries_from_end``: the transcript entries, newest first,
    consumed only back to the first entry older than the pin.

    Refuses a main-session call while a pin is held, ``metadata.source`` holds no non-empty ``blocked`` clause
    (``source_clauses``), and no entry written after the pin shows work or the owner: a tool call other than
    AskUserQuestion and PushNotification, or a result the owner dismissed or rejected (``_OWNER_REJECTED``,
    with or without a comment; read from the result alone), or a re-invocation of the session: a
    ``system``/``turn_duration`` entry, a ``user`` entry with a text block holding a ``<task-notification>``, or a
    ``queued_command`` attachment whose prompt holds one (a ``queue-operation`` is not delivered yet). A delivered
    notice carries its enqueue time, so a re-invocation stamped before the pin counts when it lies in the file
    after an entry stamped at or after the pin (the push's result, written after the pin), and is not itself a
    cutoff. An
    answered dialog clears the pin file. A dialog refused by a hook or failed
    is not work, nor a result whose call lies before the pin (launched before the push). Sidechain entries and
    entries without a timestamp are skipped. No pin, a subagent payload, a malformed input and a read that ends before
    an entry older than the pin pass."""
    import transcript  # pure parsing, stdlib only; imported here as chat_policy is

    if not isinstance(payload, dict) or is_delegate(payload) or not isinstance(pin_written, (int, float)):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or source_clauses(tool_input).get("blocked"):
        return None
    reinvoked_later = False  # a re-invocation stamped before the pin lies later in the file than this point
    for entry in entries_from_end:
        if not isinstance(entry, dict) or entry.get("isSidechain"):
            continue
        written = transcript.epoch(entry.get("timestamp"))
        if written is None:
            continue
        if _reinvoked(entry):
            if written >= pin_written:
                return None
            reinvoked_later = True
            continue
        if reinvoked_later and written >= pin_written:
            return None
        if written < pin_written:
            return _ASK_AFTER_PIN_REASON
        for block in transcript.blocks_of(entry):
            kind = block.get("type")
            if kind == "tool_result" and block.get("is_error") and (
                    transcript.result_text(block).startswith(_OWNER_REJECTED)):
                return None
            if kind == "tool_use" and block.get("name") not in ("AskUserQuestion", "PushNotification"):
                return None
    return None
