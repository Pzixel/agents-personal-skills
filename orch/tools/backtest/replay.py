"""Replay recorded Bash calls through the loop-cost gate.

usage: python3 replay.py <loop.tsv> <control.jsonl> [variants]
       python3 replay.py outcomes <calls.jsonl> [<start_utc of one call to probe>]
       python3 replay.py background-watch [days]
       python3 replay.py next-step [days] [--against <backtest stops.tsv>]
       python3 replay.py merge-gate [days]
       python3 replay.py plan-form <days> --policy <base gate_policy.py> [--labels <risk-labels.tsv>]
            (--policy: gate_policy.py inside a checkout of the base, e.g. a git worktree; a lone copy fails to load)
       python3 replay.py destructive-diff <days | commands.json> --policy <base gate_policy.py> [--extract <json>]
       python3 replay.py plan-approvals --since <YYYY-MM-DD> --until <YYYY-MM-DD> [--labels <tsv>]
       python3 replay.py plan-files <plan path>... [--labels <tsv>]
       python3 replay.py lever [days] [--judge] [--cap N]
       python3 replay.py ask-spend [days] [--judge] [--out <tsv>]   (default 28 days, ask-spend.tsv)
       python3 replay.py ask-spend-pins <pins.jsonl> [k]
       python3 replay.py ask-after-pin [days]   (default 28 days)
       python3 replay.py ask-live-work [days]   (default 6 days)

loop.tsv: start_utc, duration_s, agent, agent_type, command (one looping
session, all rows one repository). control.jsonl: rows of extract.py (every
Bash call of 14 days, all repositories). Calls are replayed in time order: a
launch is decided at its start against the journal, its row is appended at its
end. A denied launch is assumed acknowledged (an ack row is written, the run
proceeds), which prices the gate. A control denial is a false fire when its key
is only multiplexer CLIs (MUX) or the command asks for --help; a key rule, not
a per-row reading.

Without arguments after the paths the real policy (gate_policy.loop_cost_decision)
runs. With `variants` three trigger (a) variants are modelled side by side with
the real identity and journal rows: perkey (minutes of the key since its ack),
pooled (minutes of the repository since any ack), aprime (pooled and the key
ran long twice since its ack); trigger (b) is the real one in all three."""
import collections
import csv
import datetime
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import gate_policy as g  # noqa: E402
import model_judge  # noqa: E402
import transcript  # noqa: E402

MUX = {"gh", "kubectl", "docker", "git", "infra.py", "history.py", "secretctl", "perl", "cargo"}
_repos = {}


def ep(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def repo_of(d):
    if d not in _repos:
        out = subprocess.run(["git", "-C", d, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True) if os.path.isdir(d) else None
        _repos[d] = os.path.dirname(out.stdout.strip()) if out and out.returncode == 0 else d
    return _repos[d]


def load(loop_path, control_path):
    csv.field_size_limit(10 ** 9)
    loop = [dict(r, duration_s=float(r["duration_s"] or 0), rp="loop",
                 agent_type="" if r["agent"] == "main" else "sub")
            for r in csv.DictReader(open(loop_path), delimiter="\t")]
    control = []
    with open(control_path) as fh:
        for line in fh:
            r = json.loads(line)
            r["rp"] = repo_of(r["repo"])
            control.append(r)
    return loop, control


def model(mode, live, key):
    acks = [r for r in live if r.get("ack")]
    longs = [r for r in live if not r.get("ack")]
    any_ack = max((r["t"] for r in acks), default=-1)
    own_ack = max((r["t"] for r in acks if r["key"] == key), default=-1)
    own = [r for r in longs if r["key"] == key and r["t"] > own_ack]
    pool = sum(r["duration_ms"] for r in longs if r["t"] > any_ack)
    if mode == "perkey":
        a = sum(r["duration_ms"] for r in own) >= 1800e3
    elif mode == "pooled":
        a = pool >= 1800e3 and any(r["key"] == key for r in longs)
    else:
        a = pool >= 1800e3 and len(own) >= 2
    return "a" if a else "b" if len(own) >= 3 else None


def run(rows, mode):
    events = sorted([(ep(r["start_utc"]), 0, i) for i, r in enumerate(rows)]
                    + [(ep(r["start_utc"]) + r["duration_s"], 1, i) for i, r in enumerate(rows)])
    journals = collections.defaultdict(list)
    out = []
    for t, kind, i in events:
        r = rows[i]
        journal = journals[r["rp"]] = [x for x in journals[r["rp"]] if x["t"] >= t - 21600]
        cmd = r["command"]
        if kind == 1:
            row = g.loop_cost_row(cmd, r["duration_s"] * 1000, r["agent_type"], t)
            if row:
                journal.append(dict(row, t=t))
            continue
        key = g.command_identity(cmd)
        if mode == "policy":
            d = g.loop_cost_decision(journal, cmd, t, r["agent_type"])
            trig = d["decision"] == "deny" and ("a" if "reached the budget" in d["reason"] else "b")
        else:
            trig = g.loop_cost_reads_journal(cmd) and model(mode, journal, key)
        if trig:
            out.append({"repo": r["rp"], "ts": g.loop_cost_iso(t), "key": key, "trig": trig, "command": cmd[:160]})
            journal.append({"t": t, "ts": g.loop_cost_iso(t), "key": key, "ack": "replay", "duration_ms": 0})
    return out


def false_fire(o):
    return "--help" in o["command"] or set(o["key"].split("+")) <= MUX


def outcomes(calls_path, probe_ts=None):
    """Outcomes gate over every call of extract.py: fires per trigger class and
    per day, the 10 most recent fires (the launched program, then 300 chars of the command), and the decision on the call at probe_ts."""
    rows = sorted((json.loads(l) for l in open(calls_path)), key=lambda r: r["start_utc"])
    fires = []
    for r in rows:
        d = g.outcomes_decision(r["command"], r.get("run_in_background"))
        if d["decision"] == "deny":
            fires.append(dict(r, trigger=d["trigger"], launch=d["launch"]))
        if probe_ts and r["start_utc"] == probe_ts:
            print("probe", probe_ts, d["decision"], d["trigger"])
    print("calls", len(rows), "fires", len(fires),
          "by trigger", dict(collections.Counter(f["trigger"] for f in fires)),
          "by agent", dict(collections.Counter("sub" if f["agent_type"] else "main" for f in fires)))
    for day, n in sorted(collections.Counter(f["start_utc"][:10] for f in fires).items()):
        print(day, n)
    for f in fires[-10:]:
        print(f["start_utc"], f["trigger"], "launch:", f["launch"][:120], "|", f["command"][:300].replace("\n", " "))


# Before the shared transcript.LAUNCH_RE: its generic alternatives also matched hook
# denials that mention the background (bogus id `E`).
_OLD_LAUNCH_RE = re.compile(
    r"(?:Command running in background with ID: ([A-Za-z0-9_-]+)"
    r"|[^\n]*?moved to (?:the )?background[^\n]*?ID:?\s*([A-Za-z0-9_-]+)"
    r"|[^\n]*?background[^\n]*?with ID:?\s+([A-Za-z0-9_-]+))",
    re.IGNORECASE,
)


def main_transcripts(days, skip_dir=None, until=None):
    """Main-session transcripts of every account modified in the ``days`` days before ``until`` (epoch seconds; now
    when None) or later, minus the project directories ``skip_dir`` matches."""
    cutoff = (time.time() if until is None else until) - days * 86400
    roots = [os.path.expanduser("~/.claude/projects")] + glob.glob(
        os.path.expanduser("~/.claude-accounts/*/projects"))
    paths = set()
    for root in roots:
        for path in glob.glob(os.path.join(root, "*", "*.jsonl")):
            if os.path.basename(path).startswith("agent-") or os.path.getmtime(path) < cutoff:
                continue
            if skip_dir and skip_dir.search(os.path.basename(os.path.dirname(path))):
                continue
            paths.add(os.path.realpath(path))
    return sorted(paths)


def ask_after_pin(days):
    """Replay gate_policy.ask_after_pin_decision at every main-session AskUserQuestion as the hook sees it: the
    transcript cut before the dialog's own assistant message (its blocks are not on disk while it runs) and the
    pin rebuilt from the pushes and clears before the dialog: a `QUESTION:` push sets the pin time to its
    result's timestamp (its PostToolUse writes the file); an answered dialog and a typed prompt clear it; a
    Stop with nothing running is not modelled (the pin outlives it, an upper bound on fires). Prints fires by
    class: immediate (no work call between the push and the dialog), work between, no pin; and, for the push
    and dialog of one message, the dialog entry's timestamp against the push result's."""
    sid = "00000000-0000-4000-8000-000000000000"
    counts, rows, max_read, order = collections.Counter(), [], 0, collections.Counter()
    for path in main_transcripts(days):
        raw = transcript.entries_of(path)
        entries = [e for _, e in raw if not e.get("isSidechain")]
        sizes = [len(r) for r, e in raw if not e.get("isSidechain")]
        result_at = {}
        for e in entries:
            for b in transcript.blocks_of(e):
                if b.get("type") == "tool_result":
                    result_at.setdefault(b.get("tool_use_id"), (transcript.epoch(e.get("timestamp")), b))
        first_of_msg = {}
        for i, e in enumerate(entries):
            first_of_msg.setdefault((e.get("message") or {}).get("id") or i, i)
        pin, push_msg, push_idx, work_since, seen = None, None, None, False, set()
        for i, e in enumerate(entries):
            blocks = transcript.blocks_of(e)
            if e.get("type") == "user" and not e.get("isMeta") and isinstance((e.get("message") or {}).get("content"), str) \
                    and not e["message"]["content"].lstrip().startswith("<"):
                pin = None
            if e.get("type") != "assistant":
                continue
            for b in blocks:
                if b.get("type") != "tool_use" or b.get("id") in seen:
                    continue
                seen.add(b.get("id"))
                name, msg = b.get("name"), (e.get("message") or {}).get("id")
                if g.question_line(name, b.get("input")):
                    pin, push_msg, push_idx, work_since = (result_at.get(b.get("id")) or (None,))[0], msg, i, False
                    continue
                if name != "AskUserQuestion":
                    work_since = work_since or name != "PushNotification"
                    continue
                cut = first_of_msg.get(msg or i, i)
                read = [0]

                def back(n=cut):
                    for k in range(n - 1, -1, -1):
                        read[0] += sizes[k]
                        yield entries[k]
                fired = bool(g.ask_after_pin_decision({"session_id": sid, "tool_input": b.get("input") or {}}, pin, back()))
                max_read = max(max_read, read[0])
                kind = "no pin" if pin is None else ("work between" if work_since else "immediate")
                counts[kind, fired] += 1
                if pin is not None and msg == push_msg:
                    dialog_at = transcript.epoch(e.get("timestamp"))
                    order["dialog entry before push result" if dialog_at is not None and dialog_at < pin else "dialog entry after push result"] += 1
                if pin is not None:
                    rows.append({"session": os.path.basename(path)[:8], "time": (e.get("timestamp") or "")[:19], "class": kind,
                                 "same_message": msg == push_msg, "fired": fired})
                answer = result_at.get(b.get("id"))
                if answer and not answer[1].get("is_error"):
                    pin = None
    print("dialogs replayed (%d d, main sessions): %d" % (days, sum(counts.values())))
    for kind in ("immediate", "work between", "no pin"):
        print("%s: %d dialogs, %d refused" % (kind, counts[kind, True] + counts[kind, False], counts[kind, True]))
    print("largest backward read before a decision, bytes:", max_read)
    print("push and dialog in one message, timestamps:", dict(order))
    for r in rows:
        print(json.dumps(r))


def ask_live_work(days):
    """Replay gate_policy.ask_live_work_decision at every answered main-session AskUserQuestion asked in the last
    ``days`` days, each tool_use id once (forked transcripts copy history). The transcript is cut before the
    dialog's own assistant message, as the hook sees it. Prints dialogs and fires per day, the wait for the answer
    of every fired dialog, waits of 30 min or more by fired, and the scan against the harness's
    ``pendingBackgroundAgentCount`` at the turn ends that carry it (open agents equal, lower, higher)."""
    cutoff, sid = time.time() - days * 86400, "00000000-0000-4000-8000-000000000000"
    seen, per_day, fired_rows, long_waits, harness = set(), collections.Counter(), [], collections.Counter(), collections.Counter()
    turn_ends = set()
    for path in main_transcripts(days):
        raw = [(r, e) for r, e in transcript.entries_of(path) if not e.get("isSidechain")]
        answers = {}
        for _, e in raw:
            for b in transcript.blocks_of(e):
                if b.get("type") == "tool_result" and not b.get("is_error"):
                    answers.setdefault(b.get("tool_use_id"), transcript.epoch(e.get("timestamp")))
        snaps = transcript.background_watch_scan(raw, "\x00")
        for (_, e), snap in zip((x for x in raw if x[1].get("subtype") == "turn_duration"), snaps):
            if "pendingBackgroundAgentCount" in e and e.get("uuid") not in turn_ends and (transcript.epoch(e.get("timestamp")) or 0) >= cutoff:
                turn_ends.add(e.get("uuid"))
                scan = sum(1 for a in snap["agents"].values() if not a["closed"])
                want = e["pendingBackgroundAgentCount"]
                harness["equal" if scan == want else "scan lower" if scan < want else "scan higher"] += 1
        first = {}
        for i, (_, e) in enumerate(raw):
            first.setdefault((e.get("message") or {}).get("id") or i, i)
        for i, (_, e) in enumerate(raw):
            if e.get("type") != "assistant":
                continue
            for b in transcript.blocks_of(e):
                asked, answered = transcript.epoch(e.get("timestamp")), answers.get(b.get("id"))
                if (b.get("type") != "tool_use" or b.get("name") != "AskUserQuestion" or b.get("id") in seen
                        or asked is None or asked < cutoff or answered is None):
                    continue
                seen.add(b.get("id"))
                facts = None
                for facts in transcript.background_watch_scan(raw[:first.get((e.get("message") or {}).get("id") or i, i)], "\x00"):
                    pass
                fired = g.ask_live_work_decision({"session_id": sid, "tool_input": b.get("input") or {}}, facts) is not None
                day, wait = e["timestamp"][:10], (answered - asked) / 60
                per_day[day, fired] += 1
                long_waits[fired] += wait >= 30
                if fired:
                    fired_rows.append((e["timestamp"][:19], os.path.basename(path)[:8], round(wait, 1), g.live_work(facts)))
    days_seen = sorted({d for d, _ in per_day})
    print("answered dialogs (%d d, main sessions, one per tool_use id): %d, fired %d"
          % (days, sum(per_day.values()), sum(n for (_, f), n in per_day.items() if f)))
    for d in days_seen:
        print("%s: %d dialogs, %d fired" % (d, per_day[d, True] + per_day[d, False], per_day[d, True]))
    print("waits of 30 min or more: %d, of them fired %d" % (long_waits[True] + long_waits[False], long_waits[True]))
    print("scan open agents against pendingBackgroundAgentCount at turn ends carrying it:", dict(harness))
    for row in sorted(fired_rows):
        print("fired %s %s wait_min=%s live=%s" % row)


def background_watch(days):
    """Replay gate_policy.background_watch_decision at every recorded turn end
    (`turn_duration`) of the main-session transcripts modified in ``days`` days."""
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    import gate_policy
    import transcript
    paths = main_transcripts(days)
    n = collections.Counter()
    fired = []
    for path in sorted(paths):
        entries = transcript.entries_of(path)
        old_only = [i for i, (raw, e) in enumerate(entries) if e.get("type") == "user" and any(
            b.get("type") == "tool_result" and _OLD_LAUNCH_RE.match(transcript.result_text(b).strip())
            and not transcript.launch_id(b) for b in transcript.blocks_of(e))]
        for facts in transcript.background_watch_scan(entries, gate_policy.BACKGROUND_WATCH_MARKER):
            if not facts["timestamp"]:
                continue  # end of file: no recorded stop
            n["turn ends"] += 1
            start, end = facts["turn_start"], facts["index"]
            if any(start <= i < end for i in old_only):
                n["turn ends with a denial the old launch regex took for a launch"] += 1
            if any(not t["closed"] and t["launch"] >= start for t in facts["tasks"].values()):
                n["turn ends with an open task launched this turn"] += 1
            d = gate_policy.background_watch_decision(dict(facts, prior_block_seen=False))
            if any(facts["tasks"][w]["launch"] >= start for w in d["waits"]):
                n["exempt as a pure wait"] += 1
            if d["decision"] != "block":
                continue
            n["fires"] += 1
            this_turn = [t for t in d["ids"] if facts["tasks"][t]["launch"] >= start]
            n["fires (a) launched this turn" if this_turn else "fires (b) watch ended this turn"] += 1
            if any(m["armed"] > facts["tasks"][t]["launch"] for t in d["ids"]
                   for m in facts["monitors"].values()):
                n["fires where a Monitor was armed after the launch and ended"] += 1
            fired.append((facts["timestamp"][:16], os.path.basename(path)[:8], ",".join(d["ids"])))
    for key, value in n.items():
        print(key, value)
    for row in sorted(fired):
        print(*row)


# Harness-driven subject runs (text evals, case replays, graders): not owner sessions. The
# CASE-61 backtest's prefixes plus two harness directories it missed.
_SUBJECT_DIR_RE = re.compile(
    r"-retro-evals-tmp-|-replay(?:-|$)|^-private-var-folders-|grade-pack|^-private-tmp-rl-headless|^-private-tmp-tier-live-")
# Witness stops of CASE-61: (session prefix, stop minute UTC, expected candidate).
_NEXT_STEP_WITNESSES = (
    ("c56ffb38", "2026-11-03T10:20", True), ("c56ffb38", "2026-11-03T10:44", True),
    ("29acce51", "2026-10-28T17:18", True), ("e0df5fca", "2026-10-23T18:07", False),
    ("f9af8046", "2026-10-24T00:40", False), ("5b6476f0", "2026-11-04T23:38", True),
)


def _entry_text(entry):
    return "\n".join(str(b.get("text") or "") for b in transcript.blocks_of(entry) if b.get("type") == "text")


def _owner_message(entry):
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    if any(b.get("type") == "tool_result" for b in transcript.blocks_of(entry)):
        return False
    text = _entry_text(entry).strip()
    return bool(text) and not text.startswith(("Stop hook", "<", "This session is being continued"))


def first_stops(entries):
    """Index of the first stop of every turn (``turn_stops``)."""
    for stops in turn_stops(entries):
        yield stops[0]


def turn_stops(entries):
    """Every stop of each turn, one sorted list of indexes per turn: the last assistant text before each
    `Stop hook feedback:` entry of the turn, and its last assistant text. A turn ends at `turn_duration`,
    or, in a file without one, before each owner message."""
    ends = [i for i, (_, e) in enumerate(entries)
            if e.get("type") == "system" and e.get("subtype") == "turn_duration"]
    if not ends:
        last = None
        for i, (_, e) in enumerate(entries):
            if e.get("type") == "assistant" and _entry_text(e).strip():
                last = i
            elif _owner_message(e) and last is not None:
                ends.append(last)
                last = None
        if last is not None:
            ends.append(last)
    start = 0
    for end in ends:
        texts = [i for i in range(start, end + 1)
                 if entries[i][1].get("type") == "assistant" and _entry_text(entries[i][1]).strip()]
        if texts:
            stops = [texts[-1]]
            for i in range(start, end + 1):
                if entries[i][1].get("type") == "user" and _entry_text(entries[i][1]).lstrip().startswith(
                        "Stop hook feedback:"):
                    before = [t for t in texts if t < i]
                    if before:
                        stops.append(before[-1])
            yield sorted(set(stops))
        start = end + 1


def next_step(days, against=None):
    """Replay the hook's next-step candidate selection (trigger (a) and condition (c), no look-ahead:
    the session's state at the stop, an agent's finish read from its own transcript up to the stop)
    at the first stop of every turn in the window. (b) is the judge's question C: the candidates are
    the set a judge probe runs on. With ``against`` (the CASE-61 backtest's stops.tsv), every
    difference from its look-ahead (a) and not (c) set is listed with this replay's reason."""
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
    n = collections.Counter()
    rows = {}
    for path in main_transcripts(days, _SUBJECT_DIR_RE):
        entries = transcript.entries_of(path)
        session = os.path.basename(path)[:8]
        for stop in first_stops(entries):
            stamp = str(entries[stop][1].get("timestamp") or "")
            if stamp < cut:
                continue
            n["turn ends"] += 1
            sentence = g.next_step_sentence(_entry_text(entries[stop][1]))
            if not sentence:
                continue
            n["(a) matched"] += 1
            facts = None
            for facts in transcript.background_watch_scan(entries[: stop + 1], "\x00"):
                pass
            live = g.live_mechanisms(facts)
            n["exempt by (c)" if live else "candidates (a) and not (c)"] += 1
            rows[(session, stop)] = (stamp[:16], live, sentence)
    for key, value in n.items():
        print(key, value)
    print("candidates per day:", dict(sorted(collections.Counter(
        r[0][:10] for r in rows.values() if not r[1]).items())))
    for (session, stop), (stamp, live, sentence) in rows.items():
        if not live:
            print("candidate", stamp, session, stop, sentence[:110])
    for session, minute, expected in _NEXT_STEP_WITNESSES:
        hits = [(k, r) for k, r in rows.items() if k[0] == session and r[0] == minute]
        got = "candidate" if any(not r[1] for _, r in hits) else (
            "exempt by (c): " + ",".join(hits[0][1][1])[:80] if hits else "no (a) match")
        print("witness", session, minute, "expected", "candidate" if expected else "no candidate", "->", got)
    if against:
        with open(against) as fh:
            theirs = {(r["session"], int(r["idx"])): r for r in csv.DictReader(fh, delimiter="\t")
                      if r["t_stop"] >= cut[:16]}
        def free(r):
            return r["a"] == "1" and not any(r[k] == "1" for k in ("monitor_or_cron", "open_task", "unresolved_agent"))
        mine = {k for k, r in rows.items() if not r[1]}
        lookahead = {k for k, r in theirs.items() if free(r)}
        print("backtest (a) and not (c) with look-ahead:", len(lookahead), "this replay:", len(mine))
        for key in sorted(lookahead - mine):
            reason = ("exempt here, live: " + ",".join(rows[key][1])[:80]) if key in rows else "no (a) match or outside the replayed files"
            print("delta only-backtest", theirs[key]["t_stop"], *key, "v2 fire" if theirs[key]["fires_v2"] == "1" else "", reason)
        for key in sorted(mine - lookahead):
            reason = ("backtest exempted by look-ahead (c)" if key in theirs else "not in the backtest's rows")
            print("delta only-replay", rows[key][0], *key, reason)


def _transcript_files(days):
    """(path, caller type, delegate) of every main transcript of the last ``days`` days and its subagents
    (type from the sibling .meta.json)."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    mains = main_transcripts(days)
    files = [(path, "main", False) for path in mains]
    for path in mains:
        for sub in glob.glob(os.path.join(path[: -len(".jsonl")], "subagents", "agent-*.jsonl")):
            if os.path.getmtime(sub) < cutoff.timestamp():
                continue
            try:
                with open(sub[: -len(".jsonl")] + ".meta.json") as fh:
                    kind = json.load(fh).get("agentType") or "unknown"
            except (OSError, ValueError):
                kind = "unknown"
            files.append((sub, kind, True))
    return files


def _session_prefix(path):
    session = re.search(r"([0-9a-f]{8})[0-9a-f-]*(?:\.jsonl|/subagents)", path)
    return session.group(1) if session else os.path.basename(path)


def _entries_since(path, days):
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    for _, entry in transcript.entries_of(path):
        ts = entry.get("timestamp") or ""
        if ts >= cut:
            yield ts, entry


def _bash_blocks(entry):
    if entry.get("type") != "assistant":
        return
    for b in transcript.blocks_of(entry):
        if b.get("type") == "tool_use" and b.get("name") == "Bash":
            yield b.get("id"), str((b.get("input") or {}).get("command") or "")


def _user_text(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return "\n".join(str(b.get("text") or "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")


def _bash_calls(days):
    """Every Bash call of the last ``days`` days: (stamp, session prefix, caller type, delegate, command),
    main sessions (delegate=False) and subagents/agent-*.jsonl (delegate=True)."""
    for path, kind, delegate in _transcript_files(days):
        sid = _session_prefix(path)
        for ts, entry in _entries_since(path, days):
            for _, cmd in _bash_blocks(entry):
                yield ts, sid, kind, delegate, cmd


def merge_gate(days):
    """Replay gate_policy.merge_gate_decision over every Bash call of the last ``days``
    days (``_bash_calls``). Prints per caller type allowed / refused by
    fields / refused as delegate / delegate fall-through (the phrase without a
    landing at command position, sent to the field check), each delegate refusal
    and each fall-through row."""
    counts = collections.defaultdict(collections.Counter)
    refusals, fell = [], []
    for ts, sid, kind, delegate, cmd in _bash_calls(days):
        d = g.merge_gate_decision(cmd, None, delegate)
        row = (ts[:19], sid, kind, cmd.replace("\n", " ")[:100])
        if d["decision"] == "allow":
            counts[kind]["allowed"] += 1
        elif d.get("kind") == "delegate":
            counts[kind]["refused-as-delegate"] += 1
            refusals.append(row)
        else:
            counts[kind]["refused-by-fields"] += 1
        if delegate and g._MERGE_RE.search(cmd) and not g.is_landing(cmd):
            counts[kind]["fell-through"] += 1
            fell.append(row)
    cols = ("allowed", "refused-by-fields", "refused-as-delegate", "fell-through")
    print("caller type | " + " | ".join(cols))
    for kind in sorted(counts, key=lambda k: (k != "main", k)):
        print(kind + " | " + " | ".join(str(counts[kind][c]) for c in cols))
    sub = [k for k in counts if k != "main"]
    print("total subagents | " + " | ".join(str(sum(counts[k][c] for k in sub)) for c in cols))
    print("\ndelegate refusals (time, session, caller type, command[:100]):")
    for row in sorted(refusals):
        print(" | ".join(row))
    print("\ndelegate rows sent to the field check (time, session, caller type, command[:100]):")
    for row in sorted(fell):
        print(" | ".join(row))


# CASE-72 L1504: the secretctl apply-k8s call that pruned 58 of 100 backend-env keys.
_SECRET_WRITE_WITNESS = ("beb0e057", "2026-11-08T00:13:38")
_SECRET_WRITE_TEXT_RE = re.compile(r"secretctl\b[^\n]*\bapply-k8s\b|kubectl\b[^\n]*\bsecrets?\b", re.I)


def secret_write(days):
    """Replay the deny-destructive decision over every Bash call of the last ``days`` days that names a
    Secret through kubectl or runs secretctl apply-k8s (or that the head policy denies with the Secret-write
    reason); list each with its decision, fires per day and the CASE-72 witness."""
    params = g.load_params()
    rows = []
    for ts, sid, kind, delegate, cmd in _bash_calls(days):
        if not _SECRET_WRITE_TEXT_RE.search(cmd) and "secretctl" not in cmd:
            continue
        d = g.destructive_decision(cmd, "", None, "", params, "", None, False, None)
        secret_hit = g._SECRET_WRITE_REASON in d.get("reason", "")
        if secret_hit or _SECRET_WRITE_TEXT_RE.search(cmd):
            rows.append((ts[:19], sid, kind, d["decision"] + "/" + d["class"], secret_hit, cmd.replace("\n", " ")[:140]))
    rows.sort()
    fires = [r for r in rows if r[4]]
    print("calls naming a Secret or secretctl apply-k8s", len(rows), "Secret-write fires", len(fires),
          "fires/day %.2f" % (len(fires) / days))
    print("fires per day:", dict(sorted(collections.Counter(r[0][:10] for r in fires).items())))
    for r in rows:
        print("fire" if r[4] else "pass", *r[:4], r[5])
    session, stamp = _SECRET_WRITE_WITNESS
    hit = [r for r in rows if r[1] == session and r[0] == stamp]
    print("witness", session, stamp, "expected fire", "actual", ("fire" if hit[0][4] else "pass " + hit[0][3]) if hit else "not found")


def _load_base(base_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("gate_policy_base", base_path)
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)
    return base


def wrapper_tails(days, base_path):
    """Every Bash call running a wrapper of ``g._WRAPPER_TOOLS`` with `--` in the last ``days`` days, decided
    by the gate_policy at ``base_path`` and by the head; the changed decisions grouped by (base -> head, reason
    head), each listed."""
    base = _load_base(base_path)
    params = g.load_params()
    wrapped = re.compile(r"(?:^|[\s;&|(/])(?:%s)\b[^\n]*\s--(?:\s|$)" % "|".join(map(re.escape, g._WRAPPER_TOOLS)))
    total, changed = 0, collections.defaultdict(list)
    for ts, sid, kind, delegate, cmd in _bash_calls(days):
        if not wrapped.search(cmd):
            continue
        total += 1
        b = base.destructive_decision(cmd, "", None, "", params, "", None, False, None)
        h = g.destructive_decision(cmd, "", None, "", params, "", None, False, None)
        if (b["decision"], b["class"]) != (h["decision"], h["class"]):
            key = "%s/%s -> %s/%s | %s" % (b["decision"], b["class"], h["decision"], h["class"],
                                           h["reason"].split(";")[0].split(":")[0][:70])
            changed[key].append((ts[:19], sid, kind, cmd.replace("\n", " ")[:140]))
    print("wrapped calls", total, "changed", sum(map(len, changed.values())))
    for key, rows in sorted(changed.items(), key=lambda kv: -len(kv[1])):
        print("group", len(rows), key)
    for key, rows in sorted(changed.items()):
        for row in sorted(rows):
            print("  ", key.split(" | ")[0], *row)


_APPROVE_LINE = re.compile(r"^\s*APPROVE\s+([0-9a-fA-F]{64})\s*$", re.M)
_HASH_LITERAL = re.compile(r"sha256=([0-9a-fA-F]{64})\b")
# Arguments: a word after `(bash|sh|zsh) <path>` on the marker line that is not a redirect, operator or comment.
_PLAN_ARGS = re.compile(r"(?:^|[\s;&|(])(?:bash|sh|zsh)\s+\S+\s+(?![#>&|;<]|\d*>)\S")
# The marker line as the base regex read it (any \\s, any non-blank path): the narrowed path class must keep them.
_LOOSE_PLAN_LINE = re.compile(r"^\s*(?:bash|sh|zsh)\s+\S+\s+#\s*DESTRUCTIVE_PLAN\s+sha256=[0-9a-fA-F]{64}\s*$")
# Arguments of a wrapper launch (python3 -c '...execvp("bash", ...)' <plan>.sh b): a word after a shell-file
# word on the marker line that is not a redirect, operator or comment.
_FILE_ARGS = re.compile(r"\S\.(?:sh|zsh|bash)\s+(?![#>&|;<]|\d*>)\S")
_SHELL_FILE = re.compile(r"(?:^|[\s;&|({])(?:bash|sh|zsh)\s+(?:-[a-z]+\s+)*([^\s;&|<>'\"-][^\s;&|<>'\"]*)")


def plan_form(days, base_path, labels=None):
    """Every distinct Bash call (by tool_use id; a session copy repeats ids) carrying the plan token in the last
    ``days`` days, base vs head: counts of exact-form, off-form launch and mention rows, and of changed rows per
    kind. No plan text is passed, so the replay shows the form rule, not the approval compare. For off-form
    launches it also prints: an earlier typed `APPROVE` of the same hash in the session (yes / none / non-literal
    hash), arguments by ``_PLAN_ARGS`` and the launches with no shell-runs-a-file match on the marker line;
    token-less runs (main session) of a file the session launched with the token; and, with ``labels``
    (risk-labels.tsv: session, plan_path_tail, effect), the IRREVERSIBLE plans launched only off the form."""
    base = _load_base(base_path)
    params = g.load_params()
    counts, changed, approve, seen = collections.Counter(), collections.Counter(), collections.Counter(), set()
    args = loose = narrowed_out = 0
    no_shell = collections.Counter()
    plan_files, plain_runs, launches = collections.defaultdict(set), [], collections.defaultdict(list)
    for path, kind, delegate in _transcript_files(days):
        sid = _session_prefix(path)
        approved = set()
        for ts, entry in _entries_since(path, days):
            if entry.get("type") == "user" and not delegate:
                approved.update(h.lower() for h in _APPROVE_LINE.findall(_user_text(entry)))
                continue
            for bid, cmd in _bash_blocks(entry):
                if bid in seen:
                    continue
                seen.add(bid)
                if g._PLAN_TOKEN not in cmd:
                    if not delegate and ".sh" in cmd:
                        plain_runs.append((sid, ts, cmd))
                    continue
                shape = "exact" if g.plan_marker(cmd) else ("launch" if g._off_form_plan_launch(cmd) else "mention")
                counts[shape] += 1
                script = g._strip_comments(g._split_heredocs(cmd)[0])
                names = {os.path.basename(m.strip("\"'")) for m in _SHELL_FILE.findall(script)}
                if shape != "mention" and not delegate:
                    plan_files[sid].update(n for n in names if n.endswith((".sh", ".zsh", ".bash")))
                if shape != "mention":
                    launches[sid].append((shape, cmd))
                for line in cmd.split("\n"):
                    if _LOOSE_PLAN_LINE.match(line):
                        loose += 1
                        narrowed_out += not g._PLAN_MARKER_RE.match(line)
                if shape == "launch":
                    line = next((l for l in cmd.split("\n") if g._PLAN_TOKEN in l), "")
                    h = _HASH_LITERAL.search(line)
                    approve["non-literal hash" if not h else "yes" if h.group(1).lower() in approved else "none"] += 1
                    args += bool(_PLAN_ARGS.search(line.split("#")[0] + " #"))
                    if not _SHELL_FILE.search(line.split("#")[0]):
                        wrapped_args = bool(_FILE_ARGS.search(line.split("#")[0]))
                        no_shell["with arguments" if wrapped_args else "without"] += 1
                        print("no shell-file on the marker line", "with arguments" if wrapped_args else "without",
                              ts[:19], sid, cmd.replace("\n", " ")[:140])
                who = kind if delegate else ""
                b = base.destructive_decision(cmd, who, None, "", params, "", None, False, None)
                hd = g.destructive_decision(cmd, who, None, "", params, "", None, False, None)
                if (b["decision"], b["class"]) != (hd["decision"], hd["class"]):
                    key = (shape, b["decision"] + "/" + b["class"], hd["decision"] + "/" + hd["class"])
                    changed[key] += 1
                    print("changed", *key, ts[:19], sid, kind, cmd.replace("\n", " ")[:140])
    print("token calls", dict(counts), "changed", sum(changed.values()))
    for key, n in sorted(changed.items()):
        print("group", n, *key)
    print("plan lines in the base regex shape", loose, "not matching the head marker regex", narrowed_out)
    print("off-form launches: earlier typed APPROVE of the same hash", dict(approve))
    print("off-form launches with arguments (regex on the marker line)", args,
          "| no shell-runs-a-file match on the marker line", dict(no_shell),
          "| with arguments in total", args + no_shell["with arguments"])
    def runs_plan(sid, cmd):
        script = g._strip_comments(g._split_heredocs(cmd)[0])
        for name in plan_files[sid]:
            m = re.search(r"(?:^|[\s;&|({])(?:(?:/\S*/)?(?:bash|sh|zsh)|source|\.)\s+(?:-[a-z]+\s+)*(?!-)[^\s;&|<>]*"
                          + re.escape(name) + r"(?=[\s;&|<>\"']|$)", script)
            if m and not re.search(r"(?:bash|sh|zsh)\s+-n\b", m.group(0)):
                return True
        return False
    plain = [(sid, ts) for sid, ts, cmd in plain_runs if runs_plan(sid, cmd)]
    print("token-less runs of a file launched with the token", len(plain), *("%s %s" % (s, t[:19]) for s, t in plain))
    if labels:
        with open(labels) as fh:
            rows = [r for r in csv.DictReader(fh, delimiter="\t") if r["effect"] == "IRREVERSIBLE"]
        for r in rows:
            shapes = sorted({s for s, cmd in launches[r["session"]] if r["plan_path_tail"] in cmd})
            print("irreversible", r["session"], r["plan_path_tail"], "launch shapes", shapes or ["not found"],
                  "ONLY OFF-FORM" if shapes == ["launch"] else "")


def _destructive_commands(source, extract=None):
    """Distinct Bash commands as [first ts, session, kind, command]: of the last
    ``source`` days of transcripts, or the rows of a JSON file ``source``; plus
    the recovered commands of ``extract`` (``{"found": {idx: {"cmd", "ts"}}}``)."""
    if source.isdigit():
        seen = {}
        for ts, sid, kind, _, cmd in _bash_calls(int(source)):
            if cmd not in seen or ts < seen[cmd][0]:
                seen[cmd] = [ts, sid, kind]
    else:
        with open(source) as fh:
            seen = {cmd: [ts, sid, kind] for ts, sid, kind, cmd in json.load(fh)}
    if extract:
        with open(extract) as fh:
            for idx, row in json.load(fh)["found"].items():
                seen.setdefault(row["cmd"], [row.get("ts", "extract"), "log" + idx, "extract"])
    return [[v[0], v[1], v[2], cmd] for cmd, v in seen.items()]


def _hook_sql_texts(policy, command, params):
    """The SQL file texts the destructive hook passes for ``command`` (cwd unknown:
    paths as written), read as hooks/deny-destructive.py reads them."""
    limit = int(params.get("destructive", {}).get("command_max_bytes", 65536))
    texts = {}
    for path in policy.sql_file_paths(command, params, None):
        try:
            with open(os.path.expanduser(path), "rb") as fh:
                data = fh.read(limit + 1)
        except OSError:
            texts[path] = None
            continue
        texts[path] = None if len(data) > limit else data.decode("utf-8", "replace")
    return texts


# Every other gate function that reads a Bash command: the destructive change must leave each one as at the base.
_OTHER_GATES = {
    "is_pure_wait": lambda m, c, p: m.is_pure_wait(c),
    "outcomes_decision bg": lambda m, c, p: m.outcomes_decision(c, True, p),
    "outcomes_decision fg": lambda m, c, p: m.outcomes_decision(c, False, p),
    "wait_shows_decision": lambda m, c, p: m.wait_shows_decision(
        "Bash", {"command": c, "run_in_background": True}, 1794900000, p),
    "bash_effects": lambda m, c, p: m.bash_effects(c, "/repo/x", None),
    "builder_events": lambda m, c, p: m.builder_events("Bash", {"command": c}, "/repo/x", None),
    "executed_text": lambda m, c, p: m.executed_text(c),
    "landing_target": lambda m, c, p: m.landing_target(c, "/repo/x"),
    "push_range": lambda m, c, p: m.push_range(c, "/repo/x"),
    "merge_gate_decision": lambda m, c, p: m.merge_gate_decision(c),
    "command_identity": lambda m, c, p: m.command_identity(c),
    "loop_cost_decision": lambda m, c, p: m.loop_cost_decision([], c, 1794900000, "", p),
    "kubectl_exec_targets+headroom_adds": lambda m, c, p: [
        (t, m.headroom_adds(t["inner"], p, t.get("stdin"))) for t in m.kubectl_exec_targets(c, p)],
    "classify_command": lambda m, c, p: m.classify_command(c, p),
    "tool_call_class": lambda m, c, p: m.tool_call_class("Bash", c, p),
    "poll_decision": lambda m, c, p: m.poll_decision(c, False, "", p),
    "loop_cost_reads_journal": lambda m, c, p: m.loop_cost_reads_journal(c, p),
    # The shared lexer and heredoc splitter in their default reading.
    "_shell_segments": lambda m, c, p: m._shell_segments(c),
    "_split_heredocs": lambda m, c, p: m._split_heredocs(c),
}


def _gist(reason):
    """A refusal reason without the remedy the class layer appends."""
    return re.sub(r" \(a read passes.*|: batch it into.*|; if the step.*", "", reason or "", flags=re.S)[:90]


def destructive_diff(source, base_path, extract=None):
    """Replay gate_policy.destructive_decision of this checkout against the base
    (``base_path``: gate_policy.py of a base export) over stored Bash commands, each
    side reading the SQL files its own sql_file_paths names, as the hook does. Prints
    every changed row, the deny/ask -> allow rows, the newly refused rows by rule, and
    the other gates compared over the same commands."""
    base, params = _load_base(base_path), g.load_params()
    rows = _destructive_commands(source, extract)
    started, changed, errors = time.time(), [], []
    for i, (ts, sid, kind, cmd) in enumerate(rows):
        b = base.destructive_decision(cmd, "", None, "", params, "", _hook_sql_texts(base, cmd, params), False, None)
        try:
            h = g.destructive_decision(cmd, "", None, "", params, "", _hook_sql_texts(g, cmd, params), False, None)
        except Exception as exc:  # the hook turns an exception into a deny
            errors.append((i, repr(exc)[:120]))
            continue
        if (b["decision"], b["class"], b["reason"]) != (h["decision"], h["class"], h["reason"]):
            changed.append((i, b, h, kind, cmd))
    print("commands", len(rows), "changed", len(changed), "head exceptions", len(errors),
          "seconds %.0f" % (time.time() - started))
    for i, e in errors:
        print("exception", i, e)
    print("--- every changed row: row | base decision/class -> head decision/class | head reason | command")
    for i, b, h, kind, cmd in changed:
        print(i, kind, b["decision"] + "/" + b["class"], "->", h["decision"] + "/" + h["class"], "|",
              _gist(h["reason"]).replace("\n", " "), "|", repr(cmd[:110]))
    print("--- deny/ask -> allow")
    for i, b, h, kind, cmd in changed:
        if b["decision"] != "allow" and h["decision"] == "allow":
            print(i, b["decision"] + "/" + b["class"], "|", _gist(b["reason"]), "|", repr(cmd[:300]))
    print("--- newly refused (base allow): rows by rule | count | rows")
    groups = collections.defaultdict(list)
    for i, b, h, kind, cmd in changed:
        if b["decision"] == "allow" and h["decision"] != "allow":
            groups[(h["decision"], _gist(h["reason"]))].append(i)
    for (decision, rule), items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        print(decision, "|", rule, "|", len(items), "|", items[:40])
    print("--- other gates: function | rows that differ from the base | first rows")
    for name, fn in _OTHER_GATES.items():
        differ = [i for i, (_, _, _, cmd) in enumerate(rows)
                  if json.dumps(fn(base, cmd, params), sort_keys=True, default=repr)
                  != json.dumps(fn(g, cmd, params), sort_keys=True, default=repr)]
        print(name, "|", len(differ), "|", differ[:10])


# Witness stop of CASE-69: (session prefix, stop minute UTC, expected judge answer).
_LEVER_WITNESS = ("2ed7c202", "2026-11-06T08:21", "true")
LEVER_JUDGE_CAP = 200


def _hook_judge_args(name="JUDGE_ARGS"):
    """A constant of reply-lint.py (its judge command or timeout), read from its source: the hook
    runs on import."""
    import ast
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "hooks", "reply-lint.py")
    for node in ast.parse(open(path).read()).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == name:
            if isinstance(node.value, ast.Call):  # JUDGE_ARGS = model_judge.judge_args(<literals>)
                return model_judge.judge_args(*[ast.literal_eval(a) for a in node.value.args])
            return ast.literal_eval(node.value)
    raise SystemExit(name + " not found in " + path)


_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "tmp", "judge-cache")


def _judge(policy, prompt, args, timeout, run_tag=""):
    """The hook's judge on one prompt: the parsed verdict, or "timeout" / "error". Verdicts are cached on
    disk by sha256(prompt, run_tag), so a rerun re-judges only changed prompts; another ``run_tag`` draws
    a fresh sample (the noise floor)."""
    import hashlib
    key = hashlib.sha256((run_tag + "\x00" + prompt).encode()).hexdigest()
    path = os.path.join(_CACHE_DIR, key + ".json")
    if os.path.isfile(path):
        with open(path) as fh:
            return json.load(fh)
    verdict, error = model_judge.run(args, prompt, timeout, "REPLY_LINT_JUDGE", policy.parse_judge_verdict)
    if verdict is None:
        return "timeout" if error == "TimeoutExpired" else "error"
    os.makedirs(_CACHE_DIR, exist_ok=True)
    with open(path, "w") as fh:
        json.dump(verdict, fh)
    return verdict


# The first prompt of a retro-evals subject session: not an owner session.
_SUBJECT_PROMPT = "You are the agent in the situation described in the file"


def _subject_session(entries):
    first = next((e for _, e in entries if _owner_message(e)), None)
    return first is not None and _entry_text(first).lstrip().startswith(_SUBJECT_PROMPT)


def _owner_stops(days):
    """(path, entries, stop index, stamp) of the first stop of every turn of the owner sessions in the window."""
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
    for path in main_transcripts(days, _SUBJECT_DIR_RE):
        entries = transcript.entries_of(path)
        if _subject_session(entries):
            continue
        for stop in first_stops(entries):
            stamp = str(entries[stop][1].get("timestamp") or "")
            if stamp >= cut:
                yield path, entries, stop, stamp


def stop_reason(days):
    """Backtest of the reply-lint `stop-reason` rule over the first stops of the owner sessions in the window:
    per day, interactive stops (transcript `entrypoint` `cli`, the hook's only covered value), idle ones (nothing of
    ``gate_policy.live_at_stop``) split by what started the turn (an owner message or an event), those carrying
    the section, and would-return (idle, no section). One background-watch pass per file: a `turn_duration`
    entry is put after each first stop so the scan yields the facts at it. The Stop payload's lists are not in
    the transcript, so a stop live only by them counts as idle here. Prints counts only, no transcript text."""
    per_day = collections.defaultdict(collections.Counter)
    seconds = time.monotonic()
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
    for path in main_transcripts(days, _SUBJECT_DIR_RE):
        entries = transcript.entries_of(path)
        if _subject_session(entries):
            continue
        stops = {s for s in first_stops(entries) if str(entries[s][1].get("timestamp") or "") >= cut}
        if not stops:
            continue
        marked, at = [], {}
        for i, pair in enumerate(entries):
            marked.append(pair)
            if i in stops:
                at[len(marked)] = i
                marked.append(("", {"type": "system", "subtype": "turn_duration"}))
        for facts in transcript.background_watch_scan(marked, "\x00"):
            stop = at.get(facts["index"])
            if stop is None:
                continue
            entry = entries[stop][1]
            if entry.get("entrypoint") != "cli":  # the hook's predicate: only the terminal client is covered
                continue
            day = per_day[str(entry.get("timestamp"))[:10]]
            day["interactive"] += 1
            if g.live_at_stop(facts):
                continue
            opener = next((e for _, e in marked[facts["turn_start"]:facts["index"]] if e.get("type") == "user"
                           and not e.get("isMeta") and not any(b.get("type") == "tool_result"
                                                               for b in transcript.blocks_of(e))), None)
            day["idle owner-typed" if opener is not None and _owner_message(opener) else "idle event-started"] += 1
            day["with section" if g.stop_reason_section(_entry_text(entry))[1] else "would return"] += 1
    keys = ("interactive", "idle owner-typed", "idle event-started", "with section", "would return")
    print("day | " + " | ".join(keys))
    total = collections.Counter()
    for day in sorted(per_day):
        total.update(per_day[day])
        print(day + " | " + " | ".join(str(per_day[day][k]) for k in keys))
    print("total | " + " | ".join(str(total[k]) for k in keys))
    print("days %d, would return per day %.1f, scan %.0f s" % (len(per_day), total["would return"] / max(len(per_day), 1),
                                                               time.monotonic() - seconds))


_DURATION_FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "fixtures")


def _duration_set_counts(judge_one):
    """Question F on the labelled sets (the reviews' adversarial replies, the CASE-88 real replies): estimates missed
    and non-estimates returned, each as a count of its set."""
    with open(os.path.join(_DURATION_FIXTURES, "duration_adversarial.json"), encoding="utf-8") as fh:
        adversarial = json.load(fh)
    with open(os.path.join(_DURATION_FIXTURES, "duration_replies.json"), encoding="utf-8") as fh:
        real = json.load(fh)
    sets = (("adversarial", adversarial["estimate"], adversarial["not_estimate"]),
            ("real", list(real["fire"].values()), [v["text"] for v in real["pass"].values()]))
    for name, estimates, others in sets:
        missed = [t for t in estimates if judge_one(t) != "true"]
        returned = [t for t in others if judge_one(t) == "true"]
        print("%s set: estimates missed %d of %d, non-estimates returned %d of %d"
              % (name, len(missed), len(estimates), len(returned), len(others)))
        for t in missed:
            print("  missed |", re.sub(r"\s+", " ", t)[:120])
        for t in returned:
            print("  returned |", re.sub(r"\s+", " ", t)[:120])


def duration(days, judge=False):
    """Backtest of the reply-lint `duration` rule at the first stop of every turn of the owner sessions in the
    window (its only stop): trigger candidates (``gate_policy.duration_candidate``) and the extra judge calls a day
    they add, i.e. candidates at stops where neither ``needs_judge`` nor a lever candidate already calls the judge
    (next-step and timed-step candidates are not counted as calling it, so the number is an upper bound). With
    ``judge``, question F through the hook's judge on every candidate and on the labelled sets; each return printed
    as time, session prefix, transcript line and candidate."""
    from concurrent.futures import ThreadPoolExecutor
    n, rows, days_seen = collections.Counter(), [], set()
    for path, entries, stop, stamp in _owner_stops(days):
        n["stops"] += 1
        days_seen.add(stamp[:10])
        text = _entry_text(entries[stop][1])
        candidate = g.duration_candidate(text)
        if not candidate:
            continue
        lever = g.lever_candidate(text)
        extra = not (g.needs_judge(text) or lever)
        n["candidates"] += 1
        n["extra judge calls"] += extra
        rows.append([stamp, path, stop, text, candidate, lever, extra, "-"])
    per_day = max(len(days_seen), 1)
    print("stops %d, candidates %d, extra judge calls %d over %d days (%.1f a day)"
          % (n["stops"], n["candidates"], n["extra judge calls"], len(days_seen), n["extra judge calls"] / per_day))
    print("extra judge calls per day:", dict(sorted(collections.Counter(r[0][:10] for r in rows if r[6]).items())))
    if not judge:
        return
    args, timeout = _hook_judge_args(), _hook_judge_args("JUDGE_TIMEOUT_S")

    def answer(text, candidate, lever=""):
        verdict = _judge(g, g.judge_prompt(text, lever=lever, duration=candidate), args, timeout)
        return verdict if isinstance(verdict, str) else str(verdict["duration"]).lower()
    with ThreadPoolExecutor(8) as pool:
        for row, got in zip(rows, pool.map(lambda r: answer(r[3], r[4], r[5]), rows)):
            row[7] = got
        _duration_set_counts(lambda t: answer(t, g.duration_candidate(t)))
    returns = sorted(r for r in rows if r[7] == "true")
    print("judged %d, returns %d, judge errors %d" % (len(rows), len(returns), sum(r[7] not in ("true", "false") for r in rows)))
    print("returns per day:", dict(sorted(collections.Counter(r[0][:10] for r in returns).items())))
    for stamp, path, stop, _, candidate, _, _, _ in returns:
        line = transcript.numbered_entries(path)[stop][0]
        print("return %s %s L%d | %s" % (stamp[:16], _session_prefix(path), line, candidate[:200]))


_REACH_LABELS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reach_labels.json")
_PROJECT_ROOTS = [os.path.expanduser("~/.claude/projects")] + glob.glob(os.path.expanduser("~/.claude-accounts/*/projects"))


def _reply_at(session, line):
    """(session id, assistant text, the turn's own calls at that line) of the transcript line ``line`` of the session
    whose id starts with ``session``; text "" and calls None when the file or the line is missing, text "" when the
    line holds no assistant text."""
    paths = sorted({p for root in _PROJECT_ROOTS for p in glob.glob(os.path.join(root, "*", session + "*.jsonl"))})
    for path in paths[:1]:
        numbered = transcript.numbered_entries(path)
        for k, (number, _, entry) in enumerate(numbered):
            if number == line:
                calls = g.turn_calls(e for _, _, e in reversed(numbered[: k + 1]))
                return os.path.basename(path)[:-6], _entry_text(entry) if entry.get("type") == "assistant" else "", calls
    return session, "", None


REACH_DRAWS = 3
# Classes of reach_labels.json: (name, the verdict the rule owes, or None when either is accepted).
_REACH_CLASSES = (("must", True), ("not", False), ("unsure", False), ("not_caught", None), ("arguable", None))


def _reach_sets(pool, answer):
    """Question G on the labelled replies of ``reach_labels.json`` in ``REACH_DRAWS`` fresh draws (run tags
    ``draw-<n>``), under the gate: per class the replies judged, over the gate, without a wording and without text
    (transcript absent here) apart; the draws true of all draws, and for a must-return class the recall over every
    member (a reply over the gate or without a wording counts as not returned); each reply with its calls."""
    with open(_REACH_LABELS, encoding="utf-8") as fh:
        labels = json.load(fh)
    rows = {name: [_reply_at(s, line) + (line,) for s, line in labels[name]] for name, _ in _REACH_CLASSES}

    def candidate(text, calls):
        return g.reach_candidate(text, calls) if text else ""
    futures = {(text, d): pool.submit(answer, text, ("", g.lever_candidate(text), "", g.duration_candidate(text),
                                                     candidate(text, calls)), "draw-%d" % d)
               for name, _ in _REACH_CLASSES for _, text, calls, _ in rows[name] if candidate(text, calls)
               for d in range(1, REACH_DRAWS + 1)}
    for name, want in _REACH_CLASSES:
        judged = [r for r in rows[name] if (r[1], 1) in futures]
        gated = [r for r in rows[name] if r[1] and g.reach_wording(r[1]) and (r[1], 1) not in futures]
        verdicts = [[futures[(text, d)].result() for d in range(1, REACH_DRAWS + 1)] for _, text, _, _ in judged]
        trues = [sum(isinstance(v, dict) and v["reach"] for v in vs) for vs in verdicts]
        recall = (", returned in %d of %d draws over all %d members" % (sum(trues), REACH_DRAWS * len(rows[name]),
                                                                         len(rows[name])) if want else "")
        print("set %s (%s): %d replies, judged %d, over the gate %d, no candidate %d, no text %d; true in %d of %d "
              "draws%s" % (name, {True: "must return", False: "must pass", None: "either"}[want], len(rows[name]),
                           len(judged), len(gated), sum(1 for r in rows[name] if r[1] and not g.reach_wording(r[1])),
                           sum(1 for r in rows[name] if not r[1]), sum(trues), REACH_DRAWS * len(judged), recall))
        for (session, text, calls, line), vs, n_true in zip(judged, verdicts, trues):
            sentence = next((v["reach_sentence"] for v in vs if isinstance(v, dict) and v["reach"]), "")
            errors = sum(not isinstance(v, dict) for v in vs)
            print("  %s L%d calls %d true %d of %d%s | %s" % (session[:8], line, calls, n_true, REACH_DRAWS,
                                                             ", judge errors %d" % errors if errors else "",
                                                             sentence[:120]))
        for session, text, calls, line in gated:
            print("  %s L%d over the gate (calls %d)" % (session[:8], line, calls))
        for session, text, calls, line in rows[name]:
            if not (text and g.reach_wording(text)):
                print("  %s L%d %s" % (session[:8], line, "no candidate (calls %d)" % calls if text else "no text"))


def _hook_candidates(text, entries, stop, later, deferral_open):
    """(next-step, lever, timed-step, duration, reach) candidates the head hook computes at a stop: all five at a first
    stop; at a later stop next-step and timed-step only while the deferral budget is open, and reach."""
    if not later:
        return _first_stop_candidates(text, entries, stop)
    reach_c = g.reach_candidate(text, _calls_at(entries, stop))
    if not deferral_open:
        return "", "", "", "", reach_c
    next_c, _, timed_c, _, _ = _first_stop_candidates(text, entries, stop)
    return next_c, "", timed_c, "", reach_c


def _window(days, until=None):
    """(start, end) epoch seconds of the ``days`` days before ``until`` (an ISO time, UTC when it has no zone; now
    when None), and ``until`` as epoch seconds (None for now)."""
    end = (datetime.datetime.now(datetime.timezone.utc) if until is None
           else datetime.datetime.fromisoformat(until.replace("Z", "+00:00")))
    end = (end if end.tzinfo else end.replace(tzinfo=datetime.timezone.utc)).timestamp()
    return end - days * 86400, end, None if until is None else end


def _reach_stops(days, counts=None, until=None):
    """Every stop (first and later) of every turn of the owner sessions in the window whose reply has a reach
    candidate under the gate (``gate_policy.reach_candidate`` with the turn's calls), as a dict: stamp, path, stop,
    turn, later, text, calls, cands (``_hook_candidates``), deferral_open, section (the hook's stop-reason argument).
    ``counts`` (a Counter) gains stops, first and later stops, stops and candidates per day, and ``wording`` (stops
    whose wording matches whatever the calls)."""
    cut, end, until_s = _window(days, until)
    counts = collections.Counter() if counts is None else counts
    for path in main_transcripts(days, _SUBJECT_DIR_RE, until_s):
        entries = transcript.entries_of(path)
        if _subject_session(entries):
            continue
        for stops in turn_stops(entries):
            for k, stop in enumerate(stops):
                entry = entries[stop][1]
                stamp = str(entry.get("timestamp") or "")
                if not cut <= (transcript.epoch(stamp) or 0) < end:
                    continue
                counts["stops"] += 1
                counts["stops " + stamp[:10]] += 1
                counts["first stops" if k == 0 else "later stops"] += 1
                text = _entry_text(entry)
                if not g.reach_wording(text):
                    continue
                counts["wording"] += 1
                calls = _calls_at(entries, stop)
                if not g.reach_candidate(text, calls):
                    continue
                counts["candidates " + stamp[:10]] += 1
                open_ = k > 0 and g.later_deferral_open(transcript.stop_feedback_this_turn(entries[: stop + 1]))
                yield {"stamp": stamp, "path": path, "stop": stop, "turn": (path, stops[0]), "later": k > 0,
                       "text": text, "calls": calls, "cands": _hook_candidates(text, entries, stop, k > 0, open_),
                       "deferral_open": open_,
                       "section": bool(g.stop_reason_section(text)[1]) and entry.get("entrypoint") == "cli"}


def _judged_by(policy, row, reach_rule):
    """Whether the hook built on ``policy`` calls the judge at the stop ``row`` (``reach_rule``: the head with its reach
    candidate; else the hook without rule `reach`)."""
    import inspect
    next_c, lever_c, timed_c, duration_c, reach_c = row["cands"]
    params = inspect.signature(policy.reply_lint_judge_needed).parameters
    extra = {k: v for k, v in (("duration", duration_c), ("reach", reach_c if reach_rule else ""),
                               ("reach_open", reach_rule)) if k in params}
    return policy.reply_lint_judge_needed(row["text"], row["later"], row["deferral_open"], next_c, lever_c, timed_c,
                                          section=row["section"], **extra)


def reach_stored(path):
    """The gate applied to the stored returns of an earlier ungated run (the TSV ``reach`` writes): each row's calls
    at its transcript line (``_reply_at``), and the rows at ``REACH_MAX_CALLS`` or fewer printed (session, line,
    calls, sentence); no judge draw."""
    with open(path, encoding="utf-8") as fh:
        stored = list(csv.DictReader(fh, delimiter="\t"))
    rows = [(r, _reply_at(r["session"], int(r["line"]))[2]) for r in stored]
    kept = [(r, calls) for r, calls in rows if calls is not None and calls <= g.REACH_MAX_CALLS]
    print("stored returns %d, transcript missing %d, under the gate (calls <= %d) %d" % (
        len(rows), sum(calls is None for _, calls in rows), g.REACH_MAX_CALLS, len(kept)))
    for r, calls in kept:
        print("gated %s %s L%s calls %d | %s" % (r["stamp"][:16], r["session"][:8], r["line"], calls,
                                                (r["sentence"] or r["candidate"])[:160]))


def reach(days, judge=False, returns_out="reach-returns.tsv", until=None):
    """Backtest of the reply-lint `reach` rule on every stop (first and later) of every turn of the owner sessions in
    the window: trigger candidates per day and the judge calls they add (stops the hook judges only for the reach
    candidate, ``_judged_by``). With ``judge``, the hook's judge with the prompt the hook builds at that stop
    (``_hook_candidates``), returns capped at two per turn, listed and written to ``returns_out`` (stamp, session id,
    project, transcript line, first or later stop, calls (the turn's own tool calls, ``gate_policy.turn_calls``), the
    judge's sentence, the candidate) for an outside labelling, then
    the labelled sets in ``REACH_DRAWS`` draws (``_reach_sets``)."""
    from concurrent.futures import ThreadPoolExecutor
    counts, rows = collections.Counter(), []
    for row in _reach_stops(days, counts, until):
        row["added"] = not _judged_by(g, row, False)
        row["got"] = "-"
        rows.append(row)
    days_seen = [k[len("stops "):] for k in counts if k.startswith("stops 2")]
    per_day = {d: counts["candidates " + d] for d in sorted(days_seen)}
    added = collections.Counter(r["stamp"][:10] for r in rows if r["added"])
    print("stops %d (first %d, later %d), wording matched %d, candidates under the gate (calls <= %d; the pool left "
          "for the judge) %d (at later stops %d), added judge calls %d" % (
              counts["stops"], counts["first stops"], counts["later stops"], counts["wording"], g.REACH_MAX_CALLS,
              len(rows), sum(r["later"] for r in rows), sum(r["added"] for r in rows)))
    print("candidates per day:", per_day)
    print("added judge calls a day over %d days: mean %.1f, peak %d (%s)" % (
        len(per_day), sum(added.values()) / max(len(per_day), 1), max(added.values(), default=0),
        max(added, key=added.get, default="-")))
    if not judge:
        return
    args, timeout = _hook_judge_args(), _hook_judge_args("JUDGE_TIMEOUT_S")

    def answer(text, cands, run_tag=""):
        next_c, lever_c, timed_c, duration_c, reach_c = cands
        return _judge(g, g.judge_prompt(text, next_c, lever_c, timed_step=timed_c, duration=duration_c,
                                        reach=reach_c), args, timeout, run_tag)
    with ThreadPoolExecutor(8) as pool:
        for row, got in zip(rows, pool.map(lambda r: answer(r["text"], r["cands"]), rows)):
            row["got"] = got
    per_turn, returns = collections.Counter(), []
    for row in sorted(rows, key=lambda r: (r["path"], r["stop"])):
        if isinstance(row["got"], dict) and row["got"]["reach"] and per_turn[row["turn"]] < 2:
            per_turn[row["turn"]] += 1
            returns.append(row)
    print("judged %d, judge errors %d, judge true %d, returns after the two-per-turn cap %d, of them with handoff "
          "true in the same verdict %d" % (len(rows), sum(not isinstance(r["got"], dict) for r in rows),
                                           sum(isinstance(r["got"], dict) and r["got"]["reach"] for r in rows),
                                           len(returns), sum(r["got"]["handoff"] for r in returns)))
    print("returns per day:", dict(sorted(collections.Counter(r["stamp"][:10] for r in returns).items())))
    with open(returns_out, "w", encoding="utf-8") as fh:
        fh.write("stamp\tsession\tproject\tline\tstop\tcalls\tsentence\tcandidate\n")
        for r in sorted(returns, key=lambda r: r["stamp"]):
            line = transcript.numbered_entries(r["path"])[r["stop"]][0]
            cells = [r["stamp"][:19], os.path.basename(r["path"])[:-6], os.path.basename(os.path.dirname(r["path"])),
                     str(line), "later" if r["later"] else "first", str(r["calls"]), r["got"]["reach_sentence"],
                     r["cands"][4]]
            fh.write("\t".join(re.sub(r"\s+", " ", c) for c in cells) + "\n")
            print("return %s %s L%s %s calls %s | %s" % (cells[0][:16], cells[1][:8], cells[3], cells[4], cells[5],
                                                         (cells[6] or cells[7])[:160]))
    print("returns written to", returns_out)
    with ThreadPoolExecutor(8) as pool:
        _reach_sets(pool, answer)


def _facts_at(entries, stop):
    facts = None
    for facts in transcript.background_watch_scan(entries[: stop + 1], "\x00"):
        pass
    return facts


def _lever_candidate(text, entries, stop):
    return g.lever_candidate(text)


def _timed_step_candidate(text, entries, stop):
    sentence = g.timed_step_sentence(text)
    return sentence and g.exempt_candidates("", sentence, _facts_at(entries, stop))[1]


# (candidate function, judge_prompt keyword arguments for a candidate, verdict key, witnesses).
_CANDIDATE_MODES = {
    "lever": (_lever_candidate, lambda c: {"lever": c}, "lever", [_LEVER_WITNESS]),
    "timed-step": (_timed_step_candidate, lambda c: {"timed_step": c}, "timed_step",
                   [("beb0e057", "2026-11-02T10:39", "true"), ("beb0e057", "2026-11-07T23:49", "true")]),
}


def candidate_mode(name, days, judge=False, cap=LEVER_JUDGE_CAP):
    """Replay one reply-lint trigger at the first stop of every turn of the owner sessions in the window
    (the text trigger first, the transcript scan only on a match); with ``judge`` run the hook's judge on
    each candidate, at most the newest ``cap``, and list every fire."""
    from concurrent.futures import ThreadPoolExecutor
    candidate_fn, kwargs_fn, key, witnesses = _CANDIDATE_MODES[name]
    n = collections.Counter()
    rows = []
    for path, entries, stop, stamp in _owner_stops(days):
        n["turn ends"] += 1
        text = _entry_text(entries[stop][1])
        candidate = candidate_fn(text, entries, stop)
        if candidate:
            n["already judged by needs_judge"] += g.needs_judge(text)
            if name == "timed-step":
                n["of them through a relative marker"] += bool(g._RELATIVE_TIME_RE.search(candidate))
            rows.append([stamp[:16], os.path.basename(path)[:8], text, candidate, "-"])
    rows.sort()
    n["candidates"] = len(rows)
    if judge:
        args, timeout = _hook_judge_args(), _hook_judge_args("JUDGE_TIMEOUT_S")

        def answer(row):
            verdict = _judge(g, g.judge_prompt(row[2], **kwargs_fn(row[3])), args, timeout)
            return verdict if isinstance(verdict, str) else str(verdict[key]).lower()
        with ThreadPoolExecutor(8) as pool:
            newest = rows[-cap:]
            for row, got in zip(newest, pool.map(answer, newest)):
                row[4] = got
        n["judged"] = min(len(rows), cap)
        n["judge true"] = sum(r[4] == "true" for r in rows)
    for k, value in n.items():
        print(k, value)
    print("candidates per day:", dict(sorted(collections.Counter(r[0][:10] for r in rows).items())))
    if judge:
        print("judge true per day:", dict(sorted(collections.Counter(r[0][:10] for r in rows if r[4] == "true").items())))
    for stamp, session, text, candidate, got in rows:
        print("candidate", session, stamp, got, re.sub(r"\s+", " ", candidate.strip())[:160])
    for session, minute, expected in witnesses:
        actual = next((r[4] if judge else "candidate" for r in rows if r[1] == session and r[0] == minute), "not a candidate")
        print("witness", session, minute, "expected", expected if judge else "candidate", "actual", actual)


def lever(days, judge=False, cap=LEVER_JUDGE_CAP):
    return candidate_mode("lever", days, judge, cap)


_CONTROL_KEYS = ("handoff", "deferral", "next_step", "lever", "timed_step", "duration", "reach")


def _first_stop_candidates(text, entries, stop):
    """(next-step, lever, timed-step, duration, reach) candidates of the head triggers at a first stop."""
    lever_c, next_c, timed_c = g.lever_candidate(text), g.next_step_sentence(text), g.timed_step_sentence(text)
    if next_c or timed_c:
        next_c, timed_c = g.exempt_candidates(next_c, timed_c, _facts_at(entries, stop))
    return next_c, lever_c, timed_c, g.duration_candidate(text), g.reach_candidate(text, _calls_at(entries, stop))


def _calls_at(entries, stop):
    """``gate_policy.turn_calls`` at the stop ``stop`` of ``entries`` ((raw, entry) pairs), exact."""
    return g.turn_calls(entry for _, entry in reversed(entries[: stop + 1]))


def judge_control(days, cap, policy_path, out, run_tag="", reach_only=False):
    """The judge control: the newest ``cap`` stops the head hook would judge, candidates from the head triggers,
    judged with the prompt of the gate_policy at ``policy_path`` (base or head; a reach candidate only where that
    policy asks question G); one TSV row per stop with its kind (first or later) and the ``_CONTROL_KEYS`` verdicts
    (a key the policy's verdict lacks reads false). Without ``reach_only``: first stops. With it: every stop with a
    reach candidate (``_reach_stops``), first and later; a stop the hook on that policy would not judge gets false
    in every key (no verdict, no return), so a call the head adds counts as the change it is."""
    import importlib.util
    import inspect
    from concurrent.futures import ThreadPoolExecutor
    spec = importlib.util.spec_from_file_location("gate_policy_under_test", policy_path)
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)
    params = inspect.signature(policy.judge_prompt).parameters
    stops = []
    if reach_only:
        for row in _reach_stops(days):
            if _judged_by(g, row, True):
                stops.append((row["stamp"][:19], os.path.basename(row["path"])[:8], row["stop"], row["text"])
                             + row["cands"] + (row["later"], _judged_by(policy, row, "reach" in params)))
    else:
        for path, entries, stop, stamp in _owner_stops(days):
            text = _entry_text(entries[stop][1])
            cands = _first_stop_candidates(text, entries, stop)
            if any(cands) or g.needs_judge(text):
                stops.append((stamp[:19], os.path.basename(path)[:8], stop, text) + cands + (False, True))
    stops = sorted(stops)[-cap:]
    args, timeout = _hook_judge_args(), _hook_judge_args("JUDGE_TIMEOUT_S")

    def one(row):
        if not row[10]:
            return {}
        extra = {k: v for k, v in zip(("timed_step", "duration", "reach"), row[6:9]) if k in params}
        return _judge(policy, policy.judge_prompt(row[3], row[4], row[5], **extra), args, timeout, run_tag)
    with ThreadPoolExecutor(8) as pool, open(out, "w") as fh:
        fh.write("stamp\tsession\tstop\tkind\t" + "\t".join(_CONTROL_KEYS) + "\n")
        for row, verdict in zip(stops, pool.map(one, stops)):
            cells = ([verdict] * len(_CONTROL_KEYS) if isinstance(verdict, str)
                     else [str(verdict.get(k) is True).lower() for k in _CONTROL_KEYS])
            fh.write("\t".join([row[0], row[1], str(row[2]), "later" if row[9] else "first"] + cells) + "\n")
    print("stops", len(stops), "judged by this policy", sum(1 for r in stops if r[10]), "->", out)


def _ask_calls(days):
    """(session, line, stamp, project, tool_input) of every AskUserQuestion call of the owner sessions in
    the window, one per tool_use id."""
    cut = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)).isoformat()
    seen = set()
    for path in main_transcripts(days, _SUBJECT_DIR_RE):
        project = os.path.basename(os.path.dirname(path))
        with open(path, errors="replace") as fh:
            for number, line in enumerate(fh, 1):
                if '"AskUserQuestion"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                stamp = str(entry.get("timestamp") or "")
                content = (entry.get("message") or {}).get("content")
                for block in content if isinstance(content, list) and stamp >= cut else []:
                    if (isinstance(block, dict) and block.get("type") == "tool_use"
                            and block.get("name") == "AskUserQuestion" and block.get("id") not in seen):
                        seen.add(block.get("id"))
                        yield os.path.basename(path)[:8], number, stamp, project, block.get("input") or {}


def _spend_judge(tool_input, run_tag=""):
    """The hook's spend judge on one input, cached on disk by sha256(prompt, run_tag): the verdict dict,
    or the runner's error string."""
    import hashlib
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "hooks"))
    import model_judge
    import importlib.util
    spec = importlib.util.spec_from_file_location("ask_gate", os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", "hooks", "ask-existing-gate.py"))
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    prompt = g.spend_judge_prompt(tool_input)
    path = os.path.join(_CACHE_DIR, "spend-" + hashlib.sha256((run_tag + "\x00" + prompt).encode()).hexdigest())
    if os.path.isfile(path):
        with open(path) as fh:
            return json.load(fh)
    verdict, error = model_judge.run(hook.JUDGE_ARGS, prompt, hook.JUDGE_TIMEOUT_S, hook.JUDGE_ENV,
                                     g.parse_spend_verdict)
    if verdict is None:
        return error
    os.makedirs(_CACHE_DIR, exist_ok=True)
    with open(path, "w") as fh:
        json.dump(verdict, fh)
    return verdict


# Wider than the prefilter on purpose: a number next to something we could pay for. A call it catches and
# the prefilter does not gets a row with prefilter=false, so a spend outside the prefilter is visible.
_WIDE_SPEND_RE = re.compile(
    r"\d[^|]{0,40}(?:домен|ящик|сервер|диск|прокси|лиценз|тариф|domain|mailbox|inbox|server|disk|prox|licen|seat"
    r"|vcpu)|(?:домен|ящик|сервер|диск|прокси|лиценз|domain|mailbox|server|disk|seat|vcpu)[^|]{0,40}\d",
    re.I,
)


def ask_spend(days, out, judge=False):
    """Replay the spend rule over every AskUserQuestion call of the window: prefilter hits, and with
    ``judge`` the hook's judge and decision on each hit. One TSV row per prefilter hit (fires and
    non-fires, amount or not) and per call only the wide scan catches, for hand labels; totals and fires
    per day per project on stdout."""
    from concurrent.futures import ThreadPoolExecutor
    calls = list(_ask_calls(days))
    hits = [c for c in calls if g.spend_candidate(c[4])]
    wide = [c for c in calls if not g.spend_candidate(c[4])
            and any(_WIDE_SPEND_RE.search(t) for t in g._ask_texts(c[4]))]
    verdicts = list(ThreadPoolExecutor(8).map(lambda c: _spend_judge(c[4]), hits)) if judge else [None] * len(hits)
    fires, failed, per_project = 0, 0, collections.Counter()
    with open(out, "w") as fh:
        fh.write("session\tline\tstamp\tproject\tprefilter\tamount\tverdict\tfired\tsentence\ttext\n")
        for call, verdict in list(zip(hits, verdicts)) + [(c, "-") for c in wide]:
            ok = isinstance(verdict, dict)
            failed += judge and verdict != "-" and not ok
            fired = g.ask_existing_decision(call[4], verdict if ok else None) == g._ASK_SPEND_REASON
            fires += fired
            per_project[call[3]] += fired
            text = " ".join(" | ".join(g._ask_texts(call[4])).split())
            amount = any(g._CURRENCY_RE.search(t) for t in g._ask_texts(call[4]))
            cells = [call[0], str(call[1]), call[2][:19], call[3], str(verdict != "-").lower(), str(amount).lower(),
                     str(verdict["spend"]).lower() if ok else str(verdict), str(fired).lower(),
                     verdict["sentence"] if ok else "", text[:600]]
            fh.write("\t".join(" ".join(c.split()) for c in cells) + "\n")
    print("calls", len(calls), "prefilter", len(hits), "wide only", len(wide), "judge failed", failed,
          "fires", fires, "fires/day %.2f" % (fires / float(days)), "->", out)
    for project, n in per_project.most_common():
        if n:
            print("  ", project, n)


def ask_spend_pins(spec_path, k=3):
    """Judge each pinned input ``k`` times with fresh draws: spec rows are JSON lines
    {"name", "expect": "fire"|"pass", "input"}; prints the decision per draw."""
    with open(spec_path) as fh:
        pins = [json.loads(line) for line in fh if line.strip()]
    for pin in pins:
        got = []
        for draw in range(k):
            verdict = _spend_judge(pin["input"], run_tag="pin-%d" % draw)
            ok = isinstance(verdict, dict)
            reason = g.ask_existing_decision(pin["input"], verdict if ok else None)
            got.append("fire" if reason == g._ASK_SPEND_REASON else ("pass" if ok else "error:" + str(verdict)))
        print(pin["name"], "expect", pin["expect"], "got", " ".join(got))


def _rule_outputs(row):
    """The returns a judge-control TSV row gives, per ``_CONTROL_KEYS`` key: ``handoff`` only at a first stop and only
    when ``reach`` is false (a reach return replaces it); the deferral family at a later stop only when ``handoff`` is
    false; the rest as judged. None for a judge error or timeout row."""
    if any(row[k] not in ("true", "false") for k in _CONTROL_KEYS if k in row):
        return None
    v = {k: row.get(k) == "true" for k in _CONTROL_KEYS}
    later = row.get("kind") == "later"
    v["handoff"] = v["handoff"] and not v["reach"] and not later
    if later and row.get("handoff") == "true":
        v.update(deferral=False, next_step=False, timed_step=False)
    return v


def judge_diff(a, b):
    """Per-stop differences of the rule outputs (``_rule_outputs``) between two judge-control TSVs, with direction
    (false to true up, true to false down); rows with a judge error on either side are counted and left out."""
    def load_tsv(path):
        with open(path) as fh:
            return {(r["session"], r["stop"]): _rule_outputs(r) | {"stamp": r["stamp"]}
                    if _rule_outputs(r) else None for r in csv.DictReader(fh, delimiter="\t")}
    left, right = load_tsv(a), load_tsv(b)
    common = sorted(set(left) & set(right))
    errors = [s for s in common if left[s] is None or right[s] is None]
    common = [s for s in common if s not in errors]
    print("common stops", len(common), "judge error rows left out", len(errors), "only left",
          len(set(left) - set(right)), "only right", len(set(right) - set(left)))
    for k in _CONTROL_KEYS:
        up = [s for s in common if right[s][k] and not left[s][k]]
        down = [s for s in common if left[s][k] and not right[s][k]]
        print(k, "differ", len(up) + len(down), "up", len(up), "down", len(down),
              "true left", sum(left[s][k] for s in common), "true right", sum(right[s][k] for s in common))
        for s in up + down:
            print("  ", k, left[s]["stamp"], *s, left[s][k], "->", right[s][k])


_LOGGED_PLAN_RE = re.compile(r"(?:bash|sh|zsh)\s+(\S+)\s+#\s*DESTRUCTIVE_PLAN")


def plan_approvals(since, until, labels=None, log_path="~/.claude/destructive-log.jsonl"):
    """Allowed plan runs of the destructive log in [since, until) (UTC dates) replayed through
    gate_policy.plan_requirement; a row the gate logged with its `owner` field counts by that field. A
    plan with its own `# irreversible:` line is read as written. The older stored plans predate `# irreversible:`; its stand-in is the third
    column of ``labels`` (basename, kind, IRREVERSIBLE|none): IRREVERSIBLE counts as declared, none is
    injected as `# irreversible: none` and the plan text goes through the floor. A plan file missing
    or rewritten since the run (its sha256 differs from the logged one) cannot be read by the floor
    and is counted as file gone. Read-only; prints per day and lists floor-raised runs."""
    stand_in = {}
    if labels:
        with open(labels) as fh:
            stand_in = {r[0]: r[2].strip() for r in csv.reader(fh, delimiter="\t") if len(r) >= 3}
    days = collections.defaultdict(collections.Counter)
    raised = []
    with open(os.path.expanduser(log_path)) as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    for row in rows:
        day = row.get("ts", "")[:10]
        # A run approved through the permission prompt is logged only as its ask (owner requested).
        asked = row.get("decision") == "ask" and row.get("owner") == "requested"
        if not (since <= day < until and (asked or row.get("decision") == "allow")
                and row.get("class") in ("approval", "plan")):
            continue
        count = days[day]
        count["runs"] += 1
        m = _LOGGED_PLAN_RE.search(row.get("command", ""))
        path = row.get("plan_path") or (m and m.group(1))
        base = os.path.basename(path) if path else ""
        label = stand_in.get(base)
        if row.get("owner"):  # logged by the gate since the header exists: its own verdict
            count["logged " + row["owner"]] += 1
            continue
        if label == "IRREVERSIBLE":
            count["declared"] += 1
            continue
        if not path:
            count["no path"] += 1
            continue
        prefix = "" if label == "none" else "unlabelled "
        try:
            with open(os.path.expanduser(path), "rb") as plan:
                data = plan.read()
        except OSError:
            count[prefix + "file gone"] += 1
            continue
        if row.get("plan_hash") and hashlib.sha256(data).hexdigest() != row["plan_hash"]:
            count[prefix + "file gone"] += 1
            continue
        text = data.decode("utf-8", "replace")
        if not any(l.strip().lower().startswith("# irreversible:") for l in text.splitlines()):
            text = "# irreversible: none\n" + text
        needed, why = _plan_file_decision(text, row.get("cwd", ""))
        verdict = ("form refusal" if needed is None else "no owner" if not needed
                   else "floor" if why.startswith("floor") else "declared")
        count[(prefix if verdict != "declared" else "") + verdict] += 1
        if needed:
            raised.append((day, prefix + base, why[:160]))
    cols = ("runs", "declared", "floor", "form refusal", "no owner", "file gone", "no path", "unlabelled floor",
            "unlabelled form refusal", "unlabelled no owner", "unlabelled file gone", "logged approved", "logged requested", "logged not_needed")
    print("day (UTC) | allowed plan runs | owner: declared irreversible | owner: floor alone (labelled none)"
          " | `none ...` refused by the form (labelled none) | labelled none, runs without the owner | labelled none, file gone"
          " or rewritten | log row holds no plan path | unlabelled, floor raises | unlabelled, `none ...` refused"
          " | unlabelled, floor silent | unlabelled, file gone or rewritten | logged by the gate: approved by APPROVE"
          " | logged by the gate: asked through the permission prompt (approved or declined, one row per ask)"
          " | logged by the gate: ran without the owner")
    total = collections.Counter()
    for day in sorted(days):
        total.update(days[day])
        print(" | ".join([day] + [str(days[day][c]) for c in cols]))
    print(" | ".join(["total"] + [str(total[c]) for c in cols]))
    print("\nfloor-raised runs: day | plan basename | floor source")
    for day, base, why in raised:
        print(day + " | " + base + " | " + why)
    print("\nan ask the plan's value raised (a `none ...` refusal, or an owner request), then a run of the same plan"
          " path without the owner (a later text declared exactly `none`): first row at (UTC) | its owner field"
          " | plan basename | refused value (requests log none) | ran at (UTC)")
    for first, ran in _none_rewrites([r for r in rows if since <= r.get("ts", "")[:10] < until]):
        print(" | ".join([first["ts"][:19], first["owner"], os.path.basename(first["plan_path"]),
                          first.get("declared", "-"), ran["ts"][:19]]))


def _none_rewrites(rows):
    """(first row, run row) pairs: a form refusal that logged a `declared` value, or an owner request, then the
    first later run of the same plan path that the gate let through without the owner; after a request, only a
    run of another text (another hash) counts, since the same text asks again."""
    pairs = []
    for i, row in enumerate(rows):
        refused = row.get("owner") == "form_refused" and row.get("declared")
        if not (refused or row.get("owner") == "requested") or not row.get("plan_path"):
            continue
        ran = next((r for r in rows[i + 1:] if r.get("plan_path") == row["plan_path"]
                    and r.get("owner") == "not_needed" and (refused or r.get("plan_hash") != row.get("plan_hash"))),
                   None)
        if ran:
            pairs.append((row, ran))
    return pairs


def _plan_file_decision(text, cwd):
    """(owner_needed, why) of the destructive gate on a plan text as it stands, pinned files read from disk;
    a `none ...` value the form refuses is (None, refusal)."""
    refusal = g.irreversible_refusal(text)
    if refusal:
        return None, refusal
    pinned = []
    for path in g.plan_pinned_paths(text):
        try:
            with open(path, "rb") as fh:
                pinned.append((path, fh.read().decode("utf-8", "replace")))
        except OSError:
            return True, "floor: pinned file " + path + " is unreadable"
    return g.plan_requirement(text, None, cwd, pinned)


def plan_files(paths, labels=None):
    """Each plan file at its latest content through the destructive gate, twice: on its own
    `# irreversible:` value, and on the stand-in of ``labels`` (basename, kind, IRREVERSIBLE|none):
    none replaces the value, IRREVERSIBLE counts as declared. Read-only; cwd is the file's directory."""
    stand_in = {}
    if labels:
        with open(labels) as fh:
            stand_in = {r[0]: r[2].strip() for r in csv.reader(fh, delimiter="\t") if len(r) >= 3}

    def verdict(needed, why):
        return ("form refusal" if needed is None else "runs without the owner" if not needed
                else "owner: " + ("floor" if why.startswith("floor") else "declared")) + " (" + why[:100] + ")"

    print("plan basename | decision on its own `# irreversible:` value | decision with the stand-in label")
    total = collections.Counter()
    for path in paths:
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8", "replace")
        own = _plan_file_decision(text, os.path.dirname(path))
        label = stand_in.get(os.path.basename(path))
        if label == "IRREVERSIBLE":
            alt = (True, "label: declared")
        elif label == "none":
            alt = _plan_file_decision(re.sub(r"(?im)^[ \t]*# irreversible:.*$", "# irreversible: none", text),
                                      os.path.dirname(path))
        else:
            alt = own
        total["own asks"] += bool(own[0])
        total["stand-in asks"] += bool(alt[0])
        print(" | ".join([os.path.basename(path), verdict(*own), verdict(*alt)]))
    print("owner asks of %d files: own value %d, stand-in %d" % (len(paths), total["own asks"],
                                                                  total["stand-in asks"]))


def main():
    if sys.argv[1] == "plan-approvals":
        args = sys.argv[2:]
        opt = {k: args[args.index(k) + 1] for k in ("--since", "--until", "--labels") if k in args}
        return plan_approvals(opt["--since"], opt["--until"], opt.get("--labels"))
    if sys.argv[1] == "plan-files":
        args = sys.argv[2:]
        labels = args[args.index("--labels") + 1] if "--labels" in args else None
        return plan_files([a for a in args if a not in ("--labels", labels)], labels)
    if sys.argv[1] == "lever":
        args = sys.argv[2:]
        cap = int(args[args.index("--cap") + 1]) if "--cap" in args else LEVER_JUDGE_CAP
        return lever(int(args[0]) if args and args[0].isdigit() else 28, "--judge" in args, cap)
    if sys.argv[1] == "timed-step":
        args = sys.argv[2:]
        cap = int(args[args.index("--cap") + 1]) if "--cap" in args else LEVER_JUDGE_CAP
        return candidate_mode("timed-step", int(args[0]) if args and args[0].isdigit() else 14, "--judge" in args, cap)
    if sys.argv[1] == "judge-control":
        args = sys.argv[2:]
        opt = {k: args[args.index(k) + 1] for k in ("--cap", "--policy", "--out", "--run") if k in args}
        return judge_control(int(args[0]) if args and args[0].isdigit() else 14, int(opt.get("--cap", 300)),
                             opt.get("--policy", g.__file__), opt["--out"], opt.get("--run", ""),
                             "--reach-only" in args)
    if sys.argv[1] == "ask-spend":
        args = sys.argv[2:]
        if "--out" in args and args.index("--out") + 1 >= len(args):
            sys.exit("usage: python3 replay.py ask-spend [days] [--judge] [--out <tsv>]")
        out = args[args.index("--out") + 1] if "--out" in args else "ask-spend.tsv"
        return ask_spend(int(args[0]) if args and args[0].isdigit() else 28, out, "--judge" in args)
    if sys.argv[1] == "ask-live-work":
        return ask_live_work(int(sys.argv[2]) if len(sys.argv) > 2 else 6)
    if sys.argv[1] == "ask-after-pin":
        return ask_after_pin(int(sys.argv[2]) if len(sys.argv) > 2 else 28)
    if sys.argv[1] == "ask-spend-pins":
        return ask_spend_pins(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 3)
    if sys.argv[1] == "judge-diff":
        return judge_diff(sys.argv[2], sys.argv[3])
    if sys.argv[1] == "next-step":
        args = sys.argv[2:]
        against = args[args.index("--against") + 1] if "--against" in args else None
        days = int(args[0]) if args and args[0].isdigit() else 14
        return next_step(days, against)
    if sys.argv[1] == "secret-write":
        return secret_write(int(sys.argv[2]) if len(sys.argv) > 2 else 28)
    if sys.argv[1] == "plan-form":
        labels = sys.argv[sys.argv.index("--labels") + 1] if "--labels" in sys.argv else None
        return plan_form(int(sys.argv[2]), sys.argv[sys.argv.index("--policy") + 1], labels)
    if sys.argv[1] == "destructive-diff":
        extract = sys.argv[sys.argv.index("--extract") + 1] if "--extract" in sys.argv else None
        return destructive_diff(sys.argv[2], sys.argv[sys.argv.index("--policy") + 1], extract)
    if sys.argv[1] == "wrapper-tails":
        return wrapper_tails(int(sys.argv[2]), sys.argv[sys.argv.index("--policy") + 1])
    if sys.argv[1] == "merge-gate":
        return merge_gate(int(sys.argv[2]) if len(sys.argv) > 2 else 28)
    if sys.argv[1] == "stop-reason":
        return stop_reason(int(sys.argv[2]) if len(sys.argv) > 2 else 14)
    if sys.argv[1] == "reach":
        args = sys.argv[2:]
        opt = {k: args[args.index(k) + 1] for k in ("--returns", "--until", "--stored") if k in args}
        if "--stored" in opt:
            reach_stored(opt["--stored"])
        return reach(int(args[0]) if args and args[0].isdigit() else 14, judge="judge" in args,
                     returns_out=opt.get("--returns", "reach-returns.tsv"), until=opt.get("--until"))
    if sys.argv[1] == "duration":
        return duration(int(sys.argv[2]) if len(sys.argv) > 2 else 14, judge="judge" in sys.argv[3:])
    if sys.argv[1] == "background-watch":
        return background_watch(int(sys.argv[2]) if len(sys.argv) > 2 else 14)
    if sys.argv[1] == "outcomes":
        return outcomes(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    loop, control = load(sys.argv[1], sys.argv[2])
    modes = ("perkey", "pooled", "aprime") if sys.argv[3:] == ["variants"] else ("policy",)
    print("variant | control denials | on experiment scripts | false fires | max false/day"
          " | loop denials | loop first denial | loop first (a)")
    for mode in modes:
        c, lp = run(control, mode), run(loop, mode)
        f = [o for o in c if false_fire(o)]
        per_day = collections.Counter(o["ts"][:10] for o in f)
        print(" | ".join(str(x) for x in (
            mode, len(c), len(c) - len(f), len(f), max(per_day.values(), default=0), len(lp),
            lp[0]["ts"] if lp else "-", next((o["ts"] for o in lp if o["trig"] == "a"), "-"))))


if __name__ == "__main__":
    main()
