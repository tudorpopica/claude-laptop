#!/usr/bin/python3
"""When the CLI logins expire, as the watcher reads them (config "logins_watcher"): one JSON line."""
import json
import sys
from pathlib import Path

CFG = json.loads((Path(__file__).resolve().parent / "config.json").read_text())
if not CFG.get("logins_watcher"):
    print("{}")
    sys.exit(0)
sys.path.insert(0, CFG["logins_watcher"])
import watch  # noqa: E402

out = {}
for name, read in (("aws", watch.aws_sso_expiry), ("astro", watch.astro_expiry)):
    t = read()
    out[name] = t.isoformat() if t else None
print(json.dumps(out))
