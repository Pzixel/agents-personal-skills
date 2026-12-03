"""A builder task owes a design or declares itself small (gate_policy.design_gate_decision), a design-declared
builder is held before its lens pass (design_hold_decision), and an oversized task with no lens pass is recorded
at its stop (size_record, measured by checks-before-done.size_fields)."""

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))

import gate_policy  # noqa: E402

WS = "/r/.worktrees/report"
BRIEF = "task: add a nightly report\nworkspace: %s\nfiles: a.py:10\ncheck: make test\nparts: 30 min; whole; mine: whole\n" % WS
DESIGN = BRIEF + "design: required\n"


def spawn(prompt, params=None):
    return gate_policy.spawn_gate_decision("", "orch:builder", "", prompt, params)


class DesignGateTest(unittest.TestCase):
    def test_either_declaration_passes_whatever_the_size_text_says(self):
        for line in ("design: small", "design: small (one config value)", "design: required",
                     "design: required \u2014 DESIGN.md first, then stop"):
            with self.subTest(line=line):
                self.assertEqual(spawn(BRIEF + "size: about 1,100-1,400 LOC\n" + line + "\n")["decision"], "allow")

    def test_neither_or_both_declarations_are_refused_naming_both_and_the_budget(self):
        for prompt, read in (
            (BRIEF + "size: about 10 LOC\n", "neither line"),
            (BRIEF + "design: not required (test-only)\n", "neither line"),
            (BRIEF + "design: required\ndesign: small\n", "both lines"),
        ):
            with self.subTest(read=read, prompt=prompt[-30:]):
                decision = spawn(prompt)
                self.assertEqual(decision["decision"], "deny")
                self.assertIn(read, decision["reason"])
                self.assertIn("`design: small` (declares at most 50 changed lines", decision["reason"])
                self.assertIn("`design: required`", decision["reason"])

    def test_handoff_and_proof_prompts_are_exempt(self):
        self.assertEqual(spawn(BRIEF + "handoff: abc123, notes/HANDOFF.md; the spec and design stand")["decision"], "allow")
        self.assertEqual(spawn("proof\n" + BRIEF)["decision"], "allow")


def hold(tool_name, tool_input, prompt=DESIGN, simplify_exists=False):
    return gate_policy.design_hold_decision(prompt, tool_name, tool_input, simplify_exists)["decision"]


class DesignHoldTest(unittest.TestCase):
    def test_code_write_in_the_workspace_is_held_until_the_lens_file_exists(self):
        self.assertEqual(hold("Write", {"file_path": WS + "/src/report.py"}), "deny")
        self.assertEqual(hold("Edit", {"file_path": "src/report.py"}), "deny")
        self.assertEqual(hold("Write", {"file_path": WS + "/src/report.py"}, simplify_exists=True), "allow")

    def test_notes_scratch_and_paths_outside_the_workspace_pass(self):
        for path in (WS + "/orch-notes/DESIGN.md", WS + "/tmp/probe.py", "/r/other/x.py", WS + "-b/x.py"):
            with self.subTest(path=path):
                self.assertEqual(hold("Write", {"file_path": path}), "allow")

    def test_commits_are_held_and_other_commands_pass(self):
        for command, expected in (
            ("git add -A && git commit -m 'report engine'", "deny"),
            ("git -C %s commit -am wip" % WS, "deny"),
            ("git log --oneline -3", "allow"),
            ('grep -rn "git commit" docs', "allow"),
            ("python3 -m unittest", "allow"),
        ):
            with self.subTest(command=command):
                self.assertEqual(hold("Bash", {"command": command}), expected)

    def test_refusal_names_the_remaining_moves(self):
        reason = gate_policy.design_hold_decision(DESIGN, "Write", {"file_path": WS + "/a.py"}, False)["reason"]
        self.assertIn(WS + "/orch-notes/DESIGN.simplify.md", reason)
        self.assertIn("stop and reply", reason)

    def test_prompt_without_design_line_or_absolute_workspace_is_not_held(self):
        small = BRIEF + "design: small\n"
        relative = DESIGN.replace("workspace: " + WS, "workspace: .worktrees/report")
        for prompt in (small, relative):
            with self.subTest(prompt=prompt[-30:]):
                self.assertEqual(hold("Write", {"file_path": WS + "/a.py"}, prompt), "allow")


class SizeRecordTest(unittest.TestCase):
    def test_over_budget_without_lens_pass_is_recorded_with_the_declaration_and_size_text(self):
        for line, design in (("design: small\n", "small"), ("design: required\n", "required"),
                             ("handoff: abc, notes/HANDOFF.md\n", "none")):
            with self.subTest(design=design):
                self.assertEqual(
                    gate_policy.size_record(BRIEF + "size: about 5-20 LOC\n" + line, 51),
                    {"workspace": WS, "design": design, "size_declared": "about 5-20 LOC", "changed_lines": 51},
                )

    def test_nothing_is_recorded_at_the_budget_for_proof_or_unmeasured(self):
        prompt = BRIEF + "size: about 5-20 LOC\ndesign: small\n"
        for args in ((prompt, 50), ("proof\n" + prompt, 400), (prompt, None)):
            with self.subTest(args=args[1:]):
                self.assertEqual(gate_policy.size_record(*args), {})

    def test_shortstat_counts_added_plus_removed(self):
        self.assertEqual(gate_policy.shortstat_lines(" 3 files changed, 40 insertions(+), 12 deletions(-)"), 52)
        self.assertEqual(gate_policy.shortstat_lines(" 1 file changed, 1 deletion(-)"), 1)
        self.assertEqual(gate_policy.shortstat_lines(""), 0)


HOOK = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "hooks", "checks-before-done.py")


def load_hook():
    spec = importlib.util.spec_from_file_location("checks_before_done", HOOK)
    module = importlib.util.module_from_spec(spec)
    with mock.patch("sys.stdin", io.StringIO("")), contextlib.suppress(SystemExit):
        spec.loader.exec_module(module)  # the hook runs on import and exits 0 on an empty payload
    return module


def write(path, lines, data=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data if data is not None else "".join("line %d\n" % i for i in range(lines)).encode())


def git(repo, *args):
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        + list(args), check=True, capture_output=True,
    )


def feature_repo(root):
    """A branch cut from origin/main while the local main is older: since the cut, 30 lines added in a tracked
    file and a 25-line untracked file; notes, scratch, an ignored file, a binary file and a nested repository
    around them."""
    repo = os.path.join(root, "repo")
    git(root, "init", "-q", "-b", "main", repo)
    write(os.path.join(repo, "a.txt"), 10)
    write(os.path.join(repo, ".gitignore"), 0, b"ignored.log\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    write(os.path.join(repo, "b.txt"), 200)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "upstream work")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "branch", "-q", "-f", "feat", "HEAD")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    git(repo, "checkout", "-q", "feat")
    write(os.path.join(repo, "a.txt"), 40)
    for scratch in ("orch-notes/n.md", "tmp/t.txt", "sub/tmp/u.txt"):
        write(os.path.join(repo, scratch), 100)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "feature")
    write(os.path.join(repo, "new.py"), 25)
    write(os.path.join(repo, "sub", "orch-notes", "x.md"), 100)
    write(os.path.join(repo, "ignored.log"), 100)
    write(os.path.join(repo, "blob.dat"), 0, b"\0" * 10 + b"\n" * 100)
    git(repo, "init", "-q", "vendor/nested")
    write(os.path.join(repo, "vendor", "nested", "lib.py"), 100)
    return repo


class SizeMeasureTest(unittest.TestCase):
    """The stop measure: lines added plus removed since the branch left the remote default branch, untracked
    non-ignored text files counted, orch-notes/ and tmp/ left out."""

    def test_branch_changes_and_untracked_files_are_measured_against_the_remote_base(self):
        with tempfile.TemporaryDirectory() as root:
            repo = feature_repo(root)
            prompt = "task: t\nworkspace: %s\nsize: 20 LOC\ndesign: small\n" % repo
            self.assertEqual(
                load_hook().size_fields(prompt),
                {"workspace": os.path.normpath(repo), "design": "small", "size_declared": "20 LOC", "changed_lines": 55},
            )

    def test_the_whole_measure_ends_at_one_deadline(self):
        with tempfile.TemporaryDirectory() as root:
            fake = os.path.join(root, "git")
            write(fake, 0, b"#!/bin/sh\nsleep 0.6\nexit 1\n")
            os.chmod(fake, 0o755)
            hook = load_hook()
            hook.MEASURE_DEADLINE_S = 1
            started = time.monotonic()
            with mock.patch.dict(os.environ, {"PATH": root + os.pathsep + os.environ["PATH"]}):
                with contextlib.suppress(subprocess.TimeoutExpired):
                    hook.size_fields("workspace: %s\ndesign: small\n" % root)
            # five base probes of 0.6 s each take 3 s when each call has its own timeout
            self.assertLess(time.monotonic() - started, 2)

    def test_a_workspace_git_cannot_read_gives_no_fields(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(load_hook().size_fields("workspace: %s\nsize: 20 LOC\n" % root), {})

    def test_the_second_stop_writes_the_size_row(self):
        with tempfile.TemporaryDirectory() as root:
            repo = feature_repo(root)
            home = os.path.join(root, "home")
            os.makedirs(os.path.join(home, ".claude"))
            transcript = os.path.join(root, "agent.jsonl")
            prompt = "task: t\nworkspace: %s\nsize: 20 LOC\ndesign: small\ncheck: make test\n" % repo
            with open(transcript, "w") as fh:
                fh.write(json.dumps({"type": "user", "message": {"content": prompt}}) + "\n")
            payload = {"agent_type": "orch:builder", "stop_hook_active": True, "agent_transcript_path": transcript}
            env = dict(os.environ, HOME=home)
            env.pop("CLAUDE_CONFIG_DIR", None)
            subprocess.run([sys.executable, HOOK], input=json.dumps(payload), text=True, env=env, check=True)
            with open(os.path.join(home, ".claude", "checks-gate-log.jsonl")) as fh:
                rows = [json.loads(line) for line in fh]
            self.assertEqual(
                [(r["decision"], r.get("size_declared"), r.get("changed_lines")) for r in rows],
                [("second_stop", "20 LOC", 55)],
            )


if __name__ == "__main__":
    unittest.main()
