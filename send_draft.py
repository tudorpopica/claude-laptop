#!/usr/bin/python3
"""send_draft.py <job> <draft id>: the board pane's Send button, through the phone's own send code."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import server  # noqa: E402

job = server.JOBS.get(sys.argv[1]) if len(sys.argv) == 3 else None
if not job:
    print(json.dumps({"ok": False, "message": "usage: send_draft.py <job> <draft id>"}))
    sys.exit(2)
result = server.act(job, {"action": "send", "id": sys.argv[2]})
print(json.dumps(result))
sys.exit(0 if result.get("ok") else 1)
