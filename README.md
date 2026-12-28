# Laptop

A phone app for Claude Code work sessions.

- `server.py` serves a small page on `127.0.0.1:<port>`. Tailscale serve publishes it to the phone. It shows each
  job's board, pending drafts and chat, and lets the phone send a message into the session.
- Each laptop keeps its own `config.json` (see `config.example.json`). Nothing laptop-specific is in this repo.
- Sending drafts as the user (Jira, GitHub, Slack) is off unless a job lists the kinds in `"send"`.
- `UPDATE_FOR_CLAUDE.md` says how a laptop installs and updates from this repo (pull only).

Run: `python3 server.py` (Python 3.9+, no dependencies). Tests: `python3 -m unittest discover -s tests`.
