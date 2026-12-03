#!/usr/bin/env python3
"""SubagentStop hook (agent type builder): an agent that edited
files does not finish without running the check its assignment declared.

The assignment names the check; the mechanism only verifies that it ran after
the last edit. There is no built-in list of build or test commands here: the
declared check is whatever line starting with `check:` the first user message
of the agent contains.

The agent is returned at most once (a second stop arrives with
`stop_hook_active` and is let through, logged as `second_stop`), so a check that
genuinely cannot run in that environment costs one extra turn and a sentence in
the report, not a loop. Decision: gate_policy.checks_decision. After it is
emitted, at every stop, a builder with no lens pass whose workspace diff against
the merge-base (untracked files included) is over the design budget gets the size
fields on its log row (gate_policy.size_record); that never blocks. A reader of
those fields takes the last row per workspace. Any error exits 0 with no output.
"""

import datetime
import json
import os
import subprocess
import sys
import time

# Plugin layout first (hooks/../tools), the ~/.claude install as fallback;
# logs and locks stay in ~/.claude whichever copy of the hook runs.
_PLUGIN_TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")
TOOLS_DIR = (
    _PLUGIN_TOOLS if os.path.isdir(_PLUGIN_TOOLS) else os.path.expanduser("~/.claude/tools")
)
STATE_DIR = os.path.expanduser("~/.claude")
sys.path.insert(0, TOOLS_DIR)

import gate_policy  # noqa: E402

LOG_PATH = os.path.join(STATE_DIR, "checks-gate-log.jsonl")
AGENT_TYPES = frozenset({"builder"})
BLOCK_TEXT = (
    "run `{check}` through check-run, or state in your reply why it cannot be run. "
    "Then give your COMPLETE final reply again: only your last message reaches the caller, "
    "so a reply that says 'as reported above' delivers nothing"
)
# What this hook itself said last time: seeing it after the last edit means the
# agent was already returned once for this check.
BLOCK_MARKER = "through check-run, or state in your reply"


def account_of(transcript_path):
    configured = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if configured:
        return "work" if configured.rstrip("/").endswith("/work") else "default"
    if "/.claude-accounts/work/" in (transcript_path or ""):
        return "work"
    return "default"


def entries_of(path):
    out = []
    with open(path, errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def blocks_of(entry):
    message = entry.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def declared_check(entries):
    """The `check:` line of the agent's first user message, backticks kept (they
    mark the commands in a prose line)."""
    for entry in entries:
        if entry.get("type") != "user":
            continue
        for block in blocks_of(entry):
            if block.get("type") != "text":
                continue
            for line in str(block.get("text") or "").splitlines():
                stripped = line.strip().lstrip("-*").strip()
                if stripped.lower().startswith("check:"):
                    return stripped.split(":", 1)[1].strip()
        return ""
    return ""


def events_of(entries):
    """Ordered record of what the agent did: edits, commands run, and the
    reminder this hook already delivered. Files the agent wrote whole are kept
    by path, so a later run of one is read for its writes."""
    events, scripts = [], {}
    for entry in entries:
        kind = entry.get("type")
        if kind == "user":
            for block in blocks_of(entry):
                text = str(block.get("text") or "") if block.get("type") == "text" else ""
                if BLOCK_MARKER in text:
                    events.append({"kind": "reminder"})
            continue
        if kind != "assistant":
            continue
        for block in blocks_of(entry):
            if block.get("type") != "tool_use":
                continue
            for event in gate_policy.builder_events(
                block.get("name") or "", block.get("input"), entry.get("cwd") or "", scripts
            ):
                if event["kind"] == "script":
                    scripts[event["path"]] = event["body"]
                else:
                    events.append(event)
    return events


def log(record):
    try:
        record["ts"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with open(LOG_PATH, "a") as fh:
            fh.write(json.dumps(record) + "\n")
    except BaseException:
        pass


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    payload = json.loads(raw)
    agent_type = payload.get("agent_type") or ""
    if gate_policy.agent_type_name(agent_type) not in AGENT_TYPES:
        return 0

    transcript = payload.get("agent_transcript_path") or ""
    if not transcript or not os.path.isfile(transcript):
        return 0

    entries = entries_of(transcript)
    check = declared_check(entries)
    if payload.get("stop_hook_active"):
        decision = {"decision": "second_stop"}
    else:
        decision = gate_policy.checks_decision(check, events_of(entries))

    record = {
        "account": account_of(transcript),
        "agent_type": agent_type,
        "agent_id": payload.get("agent_id") or "",
        "session_id": payload.get("session_id") or "",
        "check": check,
        "decision": "undeclared" if decision.get("undeclared") else decision["decision"],
    }

    if decision["decision"] == "return":
        json.dump(
            {"decision": "block", "reason": BLOCK_TEXT.format(check=check.strip("`").strip())},
            sys.stdout,
        )
        sys.stdout.flush()
    try:
        record.update(size_fields(first_prompt(entries)))
    except BaseException:
        pass
    log(record)
    return 0


MEASURE_DEADLINE_S = 5
BASE_REFS = ("origin/HEAD", "origin/main", "origin/master", "main", "master")
EXCLUDES = (":(exclude,glob)**/orch-notes/**", ":(exclude,glob)**/tmp/**")
BINARY_PROBE_BYTES = 8000  # git's own binary probe: a NUL byte in the first 8000 bytes


def git(workspace, deadline, *args):
    """Stdout of a git call that leaves the workspace's index as it is, None on a failure; the whole measure
    shares one deadline."""
    proc = subprocess.run(
        ["git", "-C", workspace, "-c", "diff.autoRefreshIndex=false"] + list(args),
        capture_output=True, text=True, timeout=max(deadline - time.monotonic(), 0.001),
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def text_lines(path, deadline):
    """The lines git counts for a new file: 0 for a binary one, 1 for a symlink (its target path)."""
    if os.path.islink(path):
        return 1
    lines, last = 0, b"\n"
    with open(path, "rb") as fh:
        chunk = fh.read(1 << 20)
        if b"\0" in chunk[:BINARY_PROBE_BYTES]:
            return 0
        while chunk:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("text_lines", MEASURE_DEADLINE_S)
            lines += chunk.count(b"\n")
            last = chunk[-1:]
            chunk = fh.read(1 << 20)
    return lines + (last != b"\n")


def size_fields(prompt):
    """gate_policy.size_record for this stop: the workspace's added plus removed lines against its merge-base plus
    the lines of its untracked, non-ignored files, notes and scratch excluded; measured only when a record could
    follow."""
    workspace = gate_policy.prompt_workspace(prompt)
    if not workspace or gate_policy.is_proof_prompt(prompt):
        return {}
    if os.path.exists(os.path.join(workspace, "orch-notes", "DESIGN.simplify.md")):
        return {}
    deadline = time.monotonic() + MEASURE_DEADLINE_S
    base = next((b for b in (git(workspace, deadline, "merge-base", "HEAD", ref) for ref in BASE_REFS) if b), None)
    if base is None:
        return {}
    stat = git(workspace, deadline, "diff", "--shortstat", base, "--", ".", *EXCLUDES)
    untracked = git(workspace, deadline, "ls-files", "-z", "--others", "--exclude-standard", "--", ".", *EXCLUDES)
    if stat is None or untracked is None:
        return {}
    changed = gate_policy.shortstat_lines(stat) + sum(
        text_lines(os.path.join(workspace, path), deadline)
        for path in untracked.split("\0")
        if path and not path.endswith("/")  # a nested repository is listed as a directory; not counted
    )
    return gate_policy.size_record(prompt, changed, gate_policy.load_params())


def first_prompt(entries):
    for entry in entries:
        if entry.get("type") == "user":
            return "\n".join(
                str(b.get("text") or "") for b in blocks_of(entry) if b.get("type") == "text"
            )
    return ""


try:
    main()
except BaseException:
    pass
sys.exit(0)
