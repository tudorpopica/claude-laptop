# Changelog

## 2 (2026-12-29)
- Sheet: an "AI interventions" chart, corrections and steers per 100 of the user's messages, a point a week for 12
  weeks (touch a point: its week stays shown until a tap outside the chart), read from the local metrics files (`ai_metrics_dir`, default `~/.claude/watchers/ai-metrics`). Weeks under
  30 messages are grey. Nothing new leaves the laptop; no new ports or network calls.
  A dashed green line marks the goal of 5 per 100.
  A job marked `"work": false` in the metrics config.json (a coordinating or personal session) shows no chart.
- Top bar: a settings icon opens the sheet (it keeps the heat colours). The sheet header shows model and effort; the effort is the one requests really use (a per-model `modelSettings` effort in settings.json wins).

## 1 (2026-12-29)
- First shared version. Laptop-specific values (Slack workspace, logins, jobs) are in `config.json`.
- Drafts: Edit (change the text before sending, with the time it was edited) and Later (send at a date and time;
  a scheduler sends it).
- Sending as the user is opt-in per job (`"send"`), off by default.
