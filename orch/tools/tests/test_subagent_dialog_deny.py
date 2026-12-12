import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), ".."))

import gate_policy  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
HOOK = ROOT / "orch" / "hooks" / "subagent-dialog-deny.py"

# Key set and values measured on a subagent's PermissionRequest (Claude Code 2.1.337, headless
# probe); ids and paths neutral.
SUBAGENT_PAYLOAD = {
    "cwd": "/repo",
    "effort": "high",
    "hook_event_name": "PermissionRequest",
    "permission_mode": "bypassPermissions",
    "permission_suggestions": [],
    "prompt_id": "prompt-1",
    "session_id": "session-1",
    "tool_input": {"command": "for f in f_a.rs f_b.rs; do a=${${f:t:r}#f_}; echo got-$a; done"},
    "tool_name": "Bash",
    "transcript_path": "/x/session-1.jsonl",
    "agent_id": "agent-1",
    "agent_type": "general-purpose",
}
MAIN_PAYLOAD = {k: v for k, v in SUBAGENT_PAYLOAD.items() if k not in ("agent_id", "agent_type")}


def run(stdin):
    return subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, text=True)


class DecisionTest(unittest.TestCase):
    def test_subagent_in_bypass_is_denied_with_the_instruction(self):
        result = gate_policy.subagent_dialog_decision("agent-1", "bypassPermissions")
        self.assertEqual(result["decision"], "deny")
        for clause in ("Nobody answers a permission dialog raised by a subagent",
                       "bash and zsh", "deletes anything is not sent again",
                       "report the deleting part to your caller with the exact command"):
            self.assertIn(clause, result["message"])

    def test_main_thread_is_left_to_the_dialog(self):
        for agent_id in (None, ""):
            with self.subTest(agent_id=agent_id):
                self.assertEqual(gate_policy.subagent_dialog_decision(agent_id, "bypassPermissions"),
                                 {"decision": "none"})

    def test_subagent_in_another_mode_is_left_to_the_owner(self):
        for mode in ("default", "acceptEdits", "plan", "auto", "dontAsk", None):
            with self.subTest(mode=mode):
                self.assertEqual(gate_policy.subagent_dialog_decision("agent-1", mode),
                                 {"decision": "none"})


class HookTest(unittest.TestCase):
    def test_subagent_payload_prints_the_deny_decision(self):
        out = run(json.dumps(SUBAGENT_PAYLOAD))
        self.assertEqual((out.returncode, json.loads(out.stdout)), (0, {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": {"behavior": "deny", "message": gate_policy.SUBAGENT_DIALOG_DENY},
            }
        }))

    def test_main_thread_and_broken_payloads_print_nothing(self):
        for stdin in (json.dumps(MAIN_PAYLOAD), "", "not json", "[]"):
            with self.subTest(stdin=stdin[:20]):
                out = run(stdin)
                self.assertEqual((out.returncode, out.stdout), (0, ""))

    def test_hooks_json_routes_permission_request_to_the_hook(self):
        hooks = json.loads((ROOT / "orch" / "hooks" / "hooks.json").read_text())["hooks"]
        routed = [g.get("matcher") for g in hooks.get("PermissionRequest", []) for h in g["hooks"]
                  if "subagent-dialog-deny.py" in h["command"]]
        self.assertIn(routed, ([None], [""]))


if __name__ == "__main__":
    unittest.main()
