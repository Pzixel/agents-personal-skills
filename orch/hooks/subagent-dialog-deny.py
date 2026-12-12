#!/usr/bin/env python3
"""PermissionRequest hook: in a bypassPermissions session, a permission dialog
raised by a subagent's tool call (the payload carries a non-empty agent_id) is
denied at once with a message telling the agent what to do; nobody answers such
a dialog, and without the hook the call waits for a person with no limit. A
main-thread dialog, and any dialog in another permission mode, gets no output:
the built-in behaviour stands. Policy: gate_policy.subagent_dialog_decision.
Fails open (prints nothing)."""

import json
import os
import sys

_PLUGIN_TOOLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools")
TOOLS_DIR = (
    _PLUGIN_TOOLS if os.path.isdir(_PLUGIN_TOOLS) else os.path.expanduser("~/.claude/tools")
)


def main():
    payload = json.loads(sys.stdin.read())
    sys.path.insert(0, TOOLS_DIR)
    import gate_policy

    decision = gate_policy.subagent_dialog_decision(
        payload.get("agent_id"), payload.get("permission_mode")
    )
    if decision["decision"] != "deny":
        return
    sys.stdout.write(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PermissionRequest",
                    "decision": {"behavior": "deny", "message": decision["message"]},
                }
            }
        )
    )


try:
    main()
except BaseException:
    pass
sys.exit(0)
