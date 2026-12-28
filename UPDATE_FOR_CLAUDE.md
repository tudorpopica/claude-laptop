# Keeping this laptop's phone app in step

This repo is the one source for the phone app. The user changes it on another machine and pushes here. This laptop
only ever PULLS. Never push, never add a remote with write access, never copy anything from this laptop into the
repo's tracked files.

## First install
1. `git clone https://github.com/tudorpopica/claude-laptop.git ~/claude-laptop` (public, no login needed).
2. Copy `config.example.json` to `config.json` and fill in this laptop's values (watcher folder, session id, port).
   Leave `"send": []` and `"logins": {}` unless IT has approved them. `config.json`, logs, chat and status files
   are gitignored: they stay on this laptop.

## Daily update (once a day, at the first turn, or when the user says "update")
1. `git -C ~/claude-laptop fetch -q && git -C ~/claude-laptop log --oneline HEAD..origin/main` shows what is new.
   Nothing new: stop.
2. Read the `CHANGELOG.md` entries newer than the installed version.
3. Check every change against the company-laptop app limits: new or moved ports, HTTPS or network changes, new data
   leaving the laptop, sending as the user. If a change crosses one, do NOT pull it: tell the user in one line and
   draft the IT change request.
4. Otherwise `git -C ~/claude-laptop pull --ff-only`, restart the server if `server.py` changed, and tell the user
   in one line what changed.
