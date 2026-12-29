#!/usr/bin/python3
"""Laptop: one phone app for every job's board and chat, served by this Mac on 127.0.0.1:<port>.
Tailscale serve publishes it to the phone.
The work-board mod starts it from the VS Code sessions and restarts it when its heartbeat goes stale, so it
can read ~/Documents (the CSVs), which a launchd job can't.

Files, all in this folder:
  config.json              this laptop's settings (not shared): jobs, Slack workspace, logins; see config.example.json
  chat/<job>/<ms>-<id>.json  the chat as the mod logs it, one file a message: {"at", "role": you|ai|auto, "text"}
  inbox/<job>/<ms>.json    messages typed on the phone; the mod in that job's session submits them
  status/<job>.json        the mod's heartbeat: {"at", "session", "busy"}
  logins/<name>.json|.log  a login started from the phone: its pid, and the output the link is read from
Buttons do what the VS Code board's buttons do, on the same files; Send posts the Jira or GitHub comment.
"""
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import urllib.error
import urllib.request
import zlib
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
HOME = Path.home()
CFG = json.loads((BASE / "config.json").read_text())
JOBS = {j["id"]: j for j in CFG["jobs"]}
SHARED = HOME / ".claude-shared"
PY = "/usr/bin/python3"
PATHS = [str(HOME / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
ENV = {"PATH": ":".join(PATHS), "HOME": str(HOME), "LANG": "en_US.UTF-8"}
LOCK = threading.Lock()
SLACK = CFG.get("slack", {})  # {"domain": "<ws>.slack.com", "team": "T..."}
SLACK_DOMAIN = SLACK.get("domain", "app.slack.com")
for d in ("chat", "inbox", "status", "logins", "tmp", "model", "notes"):
    (BASE / d).mkdir(exist_ok=True)


def now():
    return dt.datetime.now(dt.timezone.utc)


def stamp():  # the board mod's format: UTC, minutes
    return now().strftime("%Y-%m-%d %H:%M")


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp-laptop")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    tmp.replace(path)


def run(argv, timeout=120, cwd=None):
    try:
        r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, timeout=timeout, env=ENV,
                           cwd=cwd or str(BASE))
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as err:
        return 1, f"{type(err).__name__}: {err}"


def tail(text, n=600):
    return text if len(text) <= n else "…" + text[-n:]


# MARK: drafts

def draft_kind(p):
    url = p.get("channelUrl") or ""
    if "slack.com" in url:
        return "slack"
    if "atlassian.net/browse/" in url:
        return "jira"
    if "github.com" in url:
        return "github"
    return "other"


def jira_key(url):
    m = re.search(r"/browse/([A-Z][A-Z0-9]+-\d+)", url or "")
    return m.group(1) if m else ""


def csv_for(job, key, text):
    """The CSVs a Jira draft sends: its ticket's folder holds only the files for the current draft (the
    watcher's rule). They go only when the text mentions a file, as jira_comment.py refuses the opposite."""
    if not job.get("csv") or not key:
        return [], False
    folder = Path(job["csv"]) / key
    files = sorted(f for f in folder.glob("*.csv") if f.is_file()) if folder.is_dir() else []
    return files, bool(re.search(r"(?i)\b(csv|attach|attached|file|files|spreadsheet)\b", text))


def find_ping(job, pid):
    pings = read_json(Path(job["watcher"]) / "pings_pending.json", [])
    return pings, next((p for p in pings if p.get("id") == pid), None)


def set_ping(job, pid, **fields):
    path = Path(job["watcher"]) / "pings_pending.json"
    with LOCK:
        pings = read_json(path, [])
        for p in pings:
            if p.get("id") == pid:
                for k, v in fields.items():
                    if v is None:
                        p.pop(k, None)
                    else:
                        p[k] = v
        write_json(path, pings)


# MARK: logins: CLI sign-ins (config "logins"), by a link opened on the phone

LOGINS = CFG.get("logins", {})  # name -> {"label", "argv"}

LOGIN_CACHE = {"at": 0.0, "value": {}, "astro_renew": 0.0}


def login_expiries():
    if time.time() - LOGIN_CACHE["at"] < 60:
        return LOGIN_CACHE["value"]
    code, out = run([PY, "-I", BASE / "logins_check.py"], timeout=40)
    value = read_json_str(out) if code == 0 else {}
    # the 1 h astro token renews silently while its refresh token holds, but only in its last minutes
    astro = value.get("astro")
    if (not astro or dt.datetime.fromisoformat(astro) < now() + dt.timedelta(minutes=5)) and time.time() - LOGIN_CACHE["astro_renew"] > 120:
        LOGIN_CACHE["astro_renew"] = time.time()
        run(["astro", "workspace", "list"], timeout=60)
        code, out = run([PY, "-I", BASE / "logins_check.py"], timeout=40)
        value = read_json_str(out) if code == 0 else value
    LOGIN_CACHE.update(at=time.time(), value=value)
    return value


def ai_trend(job_id, weeks=12):
    """Weekly interventions for one job from the local metrics files (kit/tools/ai-metrics writes them)."""
    import datetime as dt
    job = JOBS.get(job_id) or {}
    name = job.get("ai_metrics_job", job_id)
    data = Path(CFG.get("ai_metrics_dir") or HOME / ".claude/watchers/ai-metrics").expanduser()
    if (read_json(data / "config.json", {}).get("jobs", {}).get(name) or {}).get("work", True) is False:
        return []  # not a work job: no chart
    root = data / "daily"
    today = dt.date.today()
    start = today - dt.timedelta(days=today.weekday() + 7 * (weeks - 1))
    out = {}
    for f in sorted(root.glob("*.json")) if root.exists() else []:
        try:
            day = dt.date.fromisoformat(f.stem)
        except ValueError:
            continue
        if day < start:
            continue
        c = read_json(f, {}).get(name) or {}
        wk = (day - dt.timedelta(days=day.weekday())).isoformat()
        w = out.setdefault(wk, {"msgs": 0, "hits": 0})
        w["msgs"] += c.get("msgs", 0)
        w["hits"] += c.get("corrections", 0) + c.get("steers", 0)
    return [{"week": k, "msgs": v["msgs"], "rate": round(100 * v["hits"] / v["msgs"], 1) if v["msgs"] else None}
            for k, v in sorted(out.items())]


def read_json_str(text):
    try:
        return json.loads(text.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {}


def pid_alive(pid):
    try:
        return pid and subprocess.run(["/bin/kill", "-0", str(pid)], capture_output=True).returncode == 0
    except OSError:
        return False


ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def login_cards():
    exp = login_expiries()
    soon = now() + dt.timedelta(minutes=30)
    cards = []
    for name, spec in LOGINS.items():
        label = spec.get("label", name)
        when = exp.get(name)
        info = read_json(BASE / "logins" / f"{name}.json", {})
        running = pid_alive(info.get("pid"))
        # astro: only once it has run out and the silent renew failed; aws: 30 min ahead (no silent renew)
        expired = not when or dt.datetime.fromisoformat(when) < (now() if name == "astro" else soon)
        if not expired and not running:
            continue
        log = ANSI.sub("", (BASE / "logins" / f"{name}.log").read_text(errors="replace")) if running else ""
        urls = re.findall(r"https://[^\s'\"<>]+", log)
        code = re.findall(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b", log)
        cards.append({"type": "login", "id": f"login-{name}", "name": name, "label": label,
                      "expires": when, "running": bool(running), "url": urls[-1] if urls else "",
                      "code": code[-1] if code else ""})
    return cards


# astro's login link sends the browser back to localhost:12345, which on the phone is the phone: he pastes the
# address of the page that failed and the Mac hands it to the astro login waiting on that port
CALLBACK = re.compile(r"^http://(?:localhost|127\.0\.0\.1):12345/callback\?\S+$")


def finish_login(url):
    url = (url or "").strip()
    if not CALLBACK.match(url):
        return {"ok": False, "message": "That is not the localhost address: copy the address of the page that failed"}
    info = read_json(BASE / "logins" / "astro.json", {})
    if not pid_alive(info.get("pid")):
        return {"ok": False, "message": "The login on the Mac stopped: tap New link and sign in again"}
    try:
        with urllib.request.urlopen("http://127.0.0.1:12345/callback?" + urlparse(url).query, timeout=30) as r:
            r.read(4000)
    except urllib.error.HTTPError:
        pass
    except Exception as e:
        return {"ok": False, "message": f"The login on the Mac did not answer ({type(e).__name__}): tap New link"}
    for _ in range(20):
        if not pid_alive(info.get("pid")):
            break
        time.sleep(0.5)
    LOGIN_CACHE["at"] = 0
    tail = ANSI.sub("", (BASE / "logins" / "astro.log").read_text(errors="replace")).strip().splitlines()[-1:]
    last = re.sub(r"[A-Za-z0-9._~-]{30,}", "…", tail[0])[:160] if tail else ""
    if pid_alive(info.get("pid")):
        return {"ok": False, "message": f"Sent, but the login is still waiting: {last}"}
    return {"ok": True, "message": "Astronomer: logged in" + (f" ({last})" if last else "")}


def start_login(name):
    info_path, log_path = BASE / "logins" / f"{name}.json", BASE / "logins" / f"{name}.log"
    old = read_json(info_path, {})
    if pid_alive(old.get("pid")):
        subprocess.run(["/bin/kill", str(old["pid"])], capture_output=True)
    if name not in LOGINS:
        return {"ok": False, "message": f"No login named {name} on this laptop"}
    argv = LOGINS[name]["argv"]
    with open(log_path, "w") as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=ENV,
                                cwd=str(BASE), start_new_session=True)
    write_json(info_path, {"pid": proc.pid, "started": stamp()})
    LOGIN_CACHE["at"] = 0
    return {"ok": True, "message": "Login started: the link shows on the card in a few seconds"}


# MARK: state for the page

def job_state(job):
    w = Path(job["watcher"])
    pings = read_json(w / "pings_pending.json", [])
    cancelled = read_json(w / "cancelled.json", []) if job.get("can_cancel") else []
    gone = {(c.get("kind"), c.get("key")) for c in cancelled}
    board = read_json(w / "board.json", {})
    needs = []
    for p in pings:
        if p.get("sent") or p.get("cancelled") or ("ping", p.get("id")) in gone:
            continue
        card = {"type": draft_kind(p), "id": p["id"], "channel": p.get("channel", ""),
                "url": p.get("channelUrl", ""), "text": p.get("text", ""), "react": p.get("react", ""),
                "slack_draft": p.get("slack_draft", ""),
                "when": p.get("when", ""), "sendAt": p.get("sendAt", ""), "laterError": p.get("laterError", "")}
        if card["type"] in ("jira", "slack"):
            key = jira_key(card["url"]) if card["type"] == "jira" else slack_key(p)
            files, mentioned = csv_for(job, key, card["text"])
            card["files"] = [f.name for f in files] if mentioned else []
            card["unsent_files"] = [f.name for f in files] if not mentioned else []
        needs.append(card)
    for m in board.get("transitions") or []:
        needs.append({"type": "transition", "id": f"uv-{m['key']}", **m})
    for a in board.get("asks") or []:
        if ("ask", a) not in gone:
            needs.append({"type": "ask", "id": f"ask-{zlib.crc32(a.encode())}", "text": a})
    if job.get("logins"):
        needs += login_cards()
    sent = sorted((p for p in pings if p.get("sent")), key=lambda p: p["sent"], reverse=True)[:8]
    status = read_json(BASE / "status" / f"{job['id']}.json", {})
    pick = read_json(BASE / "model" / f"{job['id']}.json", {})
    alive = bool(status.get("at")) and time.time() - status["at"] / 1000 < 45
    inbox = sorted((BASE / "inbox" / job["id"]).glob("*.json")) if (BASE / "inbox" / job["id"]).is_dir() else []
    if not job.get("show_board", True):  # chat only: no cards, no pings
        needs, sent = [], []
    return {
        "id": job["id"], "label": job["label"], "needs": needs, "chat_only": not job.get("show_board", True), "icon": job.get("icon", ""),
        "bubble": job.get("bubble", ""), "send": job.get("send", []),
        "sent": [{"id": p["id"], "channel": p.get("channel", ""), "sent": p["sent"], "text": p.get("text", "")[:140]}
                 for p in sent],
        "board": {"updated": board.get("updated", ""), "moved": board.get("moved", ""),
                  "columns": [c for c in board.get("columns", []) if ("card", c.get("title")) not in gone]
                  if job.get("show_board", True) else [],
                  "checks": board.get("checks") or [], "validated": len(board.get("validated") or []),
                  "kpis": board.get("kpis") or []},
        "tune": {"model": pick.get("model", ""), "effort": pick.get("effort", ""),
                 "now_model": last_tune(job["id"], status, "model"), "now_effort": session_effort(last_tune(job["id"], status, "model"), last_tune(job["id"], status, "effort")),
                 "context": (status.get("usage") or {}).get("context")},
        "chat": {"online": alive, "busy": alive and (bool(status.get("busy")) or turn_open(job["id"])),
                 "queued": [t for f in inbox if (t := read_json(f, {}).get("text", ""))]},
    }


# MARK: actions

def plan_limits():
    """The account's 5 h and weekly windows: each session reports them from its last API response, so the
    highest reading of a window that has not reset yet is the freshest."""
    best = {}
    for job in CFG["jobs"]:
        for w in (read_json(BASE / "status" / f"{job['id']}.json", {}).get("usage") or {}).get("limits") or []:
            if w.get("resets") and dt.datetime.fromisoformat(w["resets"].replace("Z", "+00:00")) < now():
                continue
            if w.get("kind") and (w["kind"] not in best or w.get("pct", 0) > best[w["kind"]].get("pct", 0)):
                best[w["kind"]] = w
    return [best[k] for k in ("five_hour", "seven_day") if k in best] + [w for k, w in best.items() if k not in ("five_hour", "seven_day")]


_MAC = {"at": 0.0, "v": {}}


def mac_state():
    """The weekday wake-up (set once with sudo pmset repeat) and the power source, for the phone's Mac section."""
    if time.time() - _MAC["at"] > 60:
        sched = subprocess.run(["/usr/bin/pmset", "-g", "sched"], capture_output=True, text=True, timeout=5).stdout
        rep = sched.split("Repeating power events:", 1)[1] if "Repeating power events:" in sched else ""
        wake = next((l.strip() for l in rep.splitlines() if "wake" in l.lower()), "")
        batt = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=5).stdout
        _MAC.update(at=time.time(), v={"wake": wake, "charger": "AC Power" in batt.split("\n")[0]})
    return {**_MAC["v"], "heat": read_json(BASE / "heat.json", {})}


def stop_listed(pid):
    """The phone's Stop button: only for a process heat.json lists with stop allowed, written in the last 3 min."""
    heat = read_json(BASE / "heat.json", {})
    try:
        fresh = time.time() - dt.datetime.fromisoformat(heat.get("at", "")).timestamp() < 180
    except ValueError:
        fresh = False
    item = next((p for p in (heat.get("hot") or []) + (heat.get("leftovers") or []) if p.get("pid") == pid), None)
    if not fresh or not item or not item.get("stop"):
        return {"ok": False, "message": "Not on the list any more"}
    try:
        os.kill(pid, 15)
    except OSError:
        return {"ok": True, "message": "It had already stopped"}
    heat["hot"] = [p for p in heat.get("hot") or [] if p.get("pid") != pid]
    heat["leftovers"] = [p for p in heat.get("leftovers") or [] if p.get("pid") != pid]
    write_json(BASE / "heat.json", heat)
    return {"ok": True, "message": f"Stopped {item.get('name', 'it')}"}


def act(job, body):
    action, pid = body.get("action"), body.get("id", "")
    w = Path(job["watcher"])
    if action == "sent":
        set_ping(job, pid, sent=stamp())
        return {"ok": True, "message": "Marked sent"}
    if action == "unsend":
        set_ping(job, pid, sent=None)
        return {"ok": True, "message": "Back in the list"}
    if action == "edit":
        # the user's own wording, typed on the board or the phone, before Send
        text = str(body.get("text") or "").strip()
        if not text:
            return {"ok": False, "message": "The message can't be empty"}
        if not find_ping(job, pid)[1]:
            return {"ok": False, "message": "That draft is gone"}
        set_ping(job, pid, text=text, edited=stamp())
        return {"ok": True, "message": "Saved"}
    if action == "later":
        # sendAt: local time "YYYY-MM-DDTHH:MM"; the scheduler sends it then. Empty clears it.
        at = str(body.get("at") or "")
        if at and not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", at):
            return {"ok": False, "message": "Not a time"}
        set_ping(job, pid, sendAt=at or None, laterError=None)
        return {"ok": True, "message": f"Sends {at.replace('T', ' ')}" if at else "Schedule cleared"}
    if action == "cancel":
        pings, p = find_ping(job, pid)
        if not p:
            return {"ok": False, "message": "That draft is gone"}
        if job.get("can_cancel"):
            with LOCK:
                lst = read_json(w / "cancelled.json", [])
                if not any(c.get("kind") == "ping" and c.get("key") == pid for c in lst):
                    lst.append({"kind": "ping", "key": pid, "text": p.get("text", ""), "when": stamp()})
                    write_json(w / "cancelled.json", lst)
            run([PY, w / "q.py", "done", pid, "cancelled from the phone"], timeout=30)
        set_ping(job, pid, cancelled=stamp())
        return {"ok": True, "message": "Deleted"}
    if action == "transition":
        key = body.get("key", "")
        with LOCK:
            log = read_json(w / "transitions_pressed.json", [])
            if not any(x.get("key") == key and not x.get("done") for x in log):
                log.append({"key": key, "pressed": stamp(), "via": "phone"})
            write_json(w / "transitions_pressed.json", log)
            board = read_json(w / "board.json", {})
            board["transitions"] = [m for m in board.get("transitions") or [] if m.get("key") != key]
            write_json(w / "board.json", board)
        # move it now rather than at the next board render
        subprocess.Popen([PY, str(SHARED / "board/uv_transitions.py"), "process"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=ENV, cwd=str(BASE), start_new_session=True)
        return {"ok": True, "message": f"{key} moves to Peer Review now"}
    if action == "askdone":
        text = body.get("text", "")
        with LOCK:
            board = read_json(w / "board.json", {})
            board["asks"] = [a for a in board.get("asks") or [] if a != text]
            write_json(w / "board.json", board)
            log = read_json(w / "asks_done.json", [])
            log.append({"text": text, "done": stamp()})
            write_json(w / "asks_done.json", log)
        return {"ok": True, "message": "Done"}
    if action == "sleep":
        # the phone's Sleep button; the answer goes out before the Mac drops off
        subprocess.Popen(["/bin/sh", "-c", "sleep 2; /usr/bin/pmset sleepnow"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "message": "The Mac is going to sleep"}
    if action == "stop":
        try:
            return stop_listed(int(body.get("pid", 0)))
        except (TypeError, ValueError):
            return {"ok": False, "message": "Not on the list any more"}
    if action == "tune":
        # model and effort for this job's session, applied by the work-board mod to each request ("" = its own)
        model, effort = body.get("model", ""), body.get("effort", "")
        if model not in ("", "sonnet[1m]") or effort not in ("", "low", "medium", "high", "xhigh", "max"):
            return {"ok": False, "message": "Not a choice"}
        write_json(BASE / "model" / f"{job['id']}.json", {"model": model, "effort": effort, "at": stamp()})
        return {"ok": True, "message": "Set: from its next request"}
    if action == "callback" and job.get("logins"):
        return finish_login(body.get("text", ""))
    if action == "login" and job.get("logins"):
        return start_login(body.get("name", ""))
    if action == "send":
        pings, p = find_ping(job, pid)
        if not p or p.get("sent") or p.get("cancelled"):
            return {"ok": False, "message": "That draft is gone or already sent"}
        kind = draft_kind(p)
        # sending as the user is opt-in per laptop (config job "send": ["jira", "github", "slack"]); off by default
        if kind not in job.get("send", []):
            return {"ok": False, "message": f"Sending {kind} drafts is off on this laptop"}
        if kind == "jira":
            return send_jira(job, p)
        if kind == "github":
            return send_github(job, p)
        if kind == "slack" and not p.get("react"):
            return send_slack(job, p)
        return {"ok": False, "message": "Only Jira, GitHub and Slack drafts are sent from here"}
    return {"ok": False, "message": f"Unknown action {action}"}


def send_jira(job, p):
    pid, url = p["id"], p.get("channelUrl", "")
    key = jira_key(url)
    if not key:
        return {"ok": False, "message": "No ticket in the draft's link"}
    md, adf = BASE / "tmp" / f"{pid}.md", BASE / "tmp" / f"{pid}.json"
    md.write_text(p.get("text", ""))
    code, out = run([PY, SHARED / "draft_to_adf.py", md, adf], timeout=90)
    if code != 0:
        return {"ok": False, "message": "Could not build the comment: " + tail(out)}
    files, mentioned = csv_for(job, key, p.get("text", ""))
    argv = [PY, SHARED / "jira_comment.py", key, adf, "--user-ok", f"Send pressed on the phone for draft {pid} ({key})"]
    reply_to = re.search(r"focusedCommentId=(\d+)", url)
    if reply_to:
        argv += ["--reply-to", reply_to.group(1)]
    for f in files if mentioned else []:
        argv += ["--attach", f]
    code, out = run(argv, timeout=240)
    if code != 0:
        return {"ok": False, "message": "Not posted: " + tail(out)}
    set_ping(job, pid, sent=stamp())
    # the ticket folder keeps only files still to send (the watcher's rule): the sent ones go to the archive
    for f in files if mentioned else []:
        dest = Path(job["csv"]) / "_archive" / key
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / f.name
        if target.exists():
            target = dest / f"{f.stem}.{now().strftime('%Y%m%d%H%M')}{f.suffix}"
        shutil.move(str(f), str(target))
    names = f" with {', '.join(f.name for f in files)}" if files and mentioned else ""
    return {"ok": True, "message": f"Posted on {key}{names}"}


def slack_key(p):
    """The ticket a Slack draft is about: the first Jira key in its channel label or text."""
    m = re.search(r"\b([A-Z][A-Z0-9]+-\d+)\b", f"{p.get('channel', '')} {p.get('text', '')}")
    return m.group(1) if m else ""


def slack_html(text):
    """The draft as Slack's own clipboard HTML: @Name becomes a real mention, [t](url) a link, `x` code."""
    import html as _h
    users = read_json(BASE / "static" / "slack_users.json", {})
    names = sorted(users, key=len, reverse=True)
    out = _h.escape(text)
    blocks = []

    def keep(m):
        blocks.append("<pre data-stringify-type=\"pre\">" + m.group(1).strip("\n").replace("\n", "<br>") + "</pre>")
        return f"\x00{len(blocks) - 1}\x00"
    out = re.sub(r"```(.*?)```", keep, out, flags=re.S)
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", lambda m: f'<a href="{m.group(2)}">{m.group(1)}</a>', out)
    out = re.sub(r"`([^`]+)`", r"<code data-stringify-type=\"code\">\1</code>", out)
    out = re.sub(r"\*\*([^*\n]+)\*\*|(?<![\w*])\*([^*\n]+)\*(?![\w*])", lambda m: f"<b data-stringify-type=\"bold\">{m.group(1) or m.group(2)}</b>", out)
    out = re.sub(r"(?<![\w/])_([^_\n]+)_(?![\w])", '<i data-stringify-type="italic">\\1</i>', out)
    # consecutive "- " lines become one real Slack list
    out = re.sub(r"(?m)(?:^[-•] .*(?:\n|$))+",
                 lambda m: "<ul>" + "".join(f"<li>{ln[2:]}</li>" for ln in m.group(0).strip("\n").split("\n")) + "</ul>", out)
    if names:
        pat = re.compile("@(" + "|".join(re.escape(_h.escape(n)) for n in names) + r")(?![\w])")

        def mention(m):
            uid, label = users[_h.unescape(m.group(1))]
            return (f'<a href="https://{SLACK_DOMAIN}/team/{uid}" data-stringify-type="mention" data-stringify-id="{uid}" '
                    f'data-stringify-label="@{label}" data-member-id="{uid}" data-member-label="@{label}" '
                    f'class="c-link c-member_slug c-member_slug--link">@{label}</a>')
        out = pat.sub(mention, out)
    out = out.replace("</ul>\n", "</ul>").replace("\n", "<br>")
    out = re.sub("\x00(\\d+)\x00", lambda m: blocks[int(m.group(1))], out)
    return "<meta charset=\"utf-8\">" + out


def send_slack(job, p):
    pid, url, text = p["id"], p.get("channelUrl", ""), p.get("text", "")
    if "slack.com/archives/" not in url:
        return {"ok": False, "message": "No Slack conversation in the draft's link"}
    body, html = BASE / "tmp" / f"{pid}.txt", BASE / "tmp" / f"{pid}.html"
    # Slack reads the pasted plain text as markdown, where *x* is italic: Slack-style *bold* goes as **bold**
    body.write_text(re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"**\1**", text))
    html.write_text(slack_html(text))
    key = slack_key(p)
    files, mentioned = csv_for(job, key, text)
    argv = [PY, BASE / "slack_chrome_send.py", url, body, "--html", html] + (files if mentioned else [])
    code, out = run(argv, timeout=240)
    try:
        res = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        res = {"ok": False, "message": tail(out)}
    if code != 0 or not res.get("ok"):
        return {"ok": False, "message": "Not sent: " + res.get("message", tail(out))}
    set_ping(job, pid, sent=stamp())
    for f in files if mentioned else []:
        dest = Path(job["csv"]) / "_archive" / key
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / f.name
        if target.exists():
            target = dest / f"{f.stem}.{now().strftime('%Y%m%d%H%M')}{f.suffix}"
        shutil.move(str(f), str(target))
    with open(SHARED / "comment_ledger.jsonl", "a") as ledger:
        ledger.write(json.dumps({"kind": "posted", "where": f"slack {url}", "ping_id": pid, "text": text,
                                 "via": "Send", "at": now().isoformat()}) + "\n")
    names = f" with {', '.join(f.name for f in files)}" if files and mentioned else ""
    return {"ok": True, "message": f"Sent in Slack{names}"}


def as_markdown(text):  # the board's GitHub flavour: '•' lines become Markdown items
    return re.sub(r"(?m)^•\s+", "- ", text)


def send_github(job, p):
    pid, url, text = p["id"], p.get("channelUrl", ""), as_markdown(p.get("text", ""))
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/pull/(\d+)(?:[^#]*#discussion_r(\d+))?", url)
    if not m:
        return {"ok": False, "message": "No PR in the draft's link"}
    owner, repo, num, thread = m.groups()
    body = BASE / "tmp" / f"{pid}.md"
    body.write_text(text)
    if thread:
        code, out = run(["gh", "api", "-X", "POST", f"repos/{owner}/{repo}/pulls/{num}/comments/{thread}/replies",
                         "-F", f"body=@{body}", "--jq", ".html_url"])
    else:
        code, out = run(["gh", "pr", "comment", num, "-R", f"{owner}/{repo}", "--body-file", body])
    if code != 0:
        return {"ok": False, "message": "Not posted: " + tail(out)}
    set_ping(job, pid, sent=stamp())
    with open(SHARED / "comment_ledger.jsonl", "a") as ledger:
        ledger.write(json.dumps({"kind": "posted", "where": f"github {owner}/{repo}#{num}", "ping_id": pid,
                                 "text": p.get("text", ""), "via": "phone Send", "at": now().isoformat()}) + "\n")
    return {"ok": True, "message": f"Posted on #{num}"}


# MARK: chat

PHONE_PREFIX = "(from my phone) "
TAIL_BYTES = 40_000_000          # first read: the transcript's last 40 MB (they grow to GBs)
KEEP = 400
TRANSCRIPTS = {}                 # job id -> {"path", "offset", "msgs", "turn"}
PASTED = re.compile(r'<pasted_content id="([^"]+)">\n?(.*?)\n?</pasted_content id="\1">', re.S)
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def transcript_path(session):
    hits = sorted(Path.home().glob(f".claude/projects/*/{session}.jsonl"), key=lambda p: p.stat().st_size)
    return hits[-1] if hits else None


def prompt_message(r, text):
    """A user row as a chat line: the user's own words, a folded automatic line, or None to hide it."""
    origin = (r.get("origin") or {}).get("kind", "")
    text = REMINDER.sub("", text).strip()
    if not text:
        return None
    if text.startswith(PHONE_PREFIX):
        return {"role": "you", "text": text[len(PHONE_PREFIX):], "via": "phone"}
    if origin == "human" and not r.get("isMeta"):
        pasted = [m.group(2) for m in PASTED.finditer(text)]
        return {"role": "you", "text": PASTED.sub("", text).strip(), "pasted": pasted}
    if text.startswith("<task-notification>"):
        m = re.search(r"<summary>(.*?)</summary>", text, re.S)
        return {"role": "auto", "label": "background task", "text": (m.group(1) if m else "finished").strip()}
    if r.get("isCompactSummary"):
        return {"role": "auto", "label": "context compacted", "text": ""}
    if text.startswith("[Request interrupted"):
        return {"role": "note", "text": "Interrupted"}
    if text.startswith(("Stop hook feedback", "Permission granted", "<command-", "<local-command", "[SYSTEM NOTIFICATION",
                        "Caveat:")):
        return None
    if r.get("isMeta") or origin:
        first = text.split("\n", 1)[0]
        return {"role": "auto", "label": "watcher round" if "q.py brief" in first else (origin or "automatic"), "text": text}
    return {"role": "you", "text": text}


MCP_NAMES = {"claude_ai_Slack": "Slack", "atlassian": "Jira", "claude_ai_Atlassian_Rovo": "Jira", "circleci": "CircleCI",
             "claude_ai_Gmail": "Gmail", "claude_ai_Google_Drive": "Drive"}


def describe(block):
    """What a tool call is doing, in a few words: Bash and Agent carry their own description; never the command itself."""
    name, inp = block.get("name", ""), block.get("input") or {}
    if isinstance(inp.get("description"), str) and inp["description"].strip():
        return inp["description"].strip()
    base = Path(str(inp.get("file_path") or inp.get("path") or "")).name
    simple = {"Read": f"Reading {base}", "Edit": f"Editing {base}", "Write": f"Writing {base}", "MultiEdit": f"Editing {base}",
              "Grep": "Searching the code", "Glob": "Looking for files", "WebSearch": "Searching the web",
              "WebFetch": "Reading a web page", "Skill": f"Using the {inp.get('skill', '')} skill", "ToolSearch": "Loading tools",
              "TaskStop": "Stopping a task", "ScheduleWakeup": "Scheduling the next round", "Monitor": "Watching a log"}
    if name in simple:
        return simple[name]
    if name.startswith("mcp__"):
        parts = name.split("__")
        server = MCP_NAMES.get(parts[1], parts[1].replace("claude_ai_", "").replace("_", " "))
        return f"{server}: {parts[-1].replace('_', ' ').replace(server.lower() + ' ', '')}"
    return name


def prompt_messages(r, text):
    """Messages queued while the session was busy reach it as one prompt, one per line: split them back."""
    parts = re.split(r"\n+(?=" + re.escape(PHONE_PREFIX) + ")", text.strip()) if PHONE_PREFIX in text else [text]
    return [m for m in (prompt_message(r, part) for part in parts) if m]


def parse_rows(t, data):
    for line in data.split(b"\n"):
        queued = b'"queued_command"' in line     # a message sent while the session was mid-turn
        if not line or (not queued and b'"type":"user"' not in line and b'"type":"assistant"' not in line):
            continue
        if not queued and b'"tool_result"' in line and b'"type":"user"' in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("type") == "attachment" and (r.get("attachment") or {}).get("type") == "queued_command":
            a = r["attachment"]
            origin = a.get("origin") or {"kind": "human" if a.get("humanTurn") else "automatic"}
            r = {**r, "type": "user", "origin": origin, "isMeta": not a.get("humanTurn") and origin.get("kind") != "human",
                 "message": {"content": a.get("prompt")}}
        if r.get("type") not in ("user", "assistant") or r.get("isSidechain"):
            continue
        try:
            ms = int(dt.datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp() * 1000)
        except (KeyError, ValueError):
            ms = 0
        content = (r.get("message") or {}).get("content")
        t["last_ms"] = ms
        if r["type"] == "assistant":
            t["open"] = (r.get("message") or {}).get("stop_reason") != "end_turn"
        elif not (isinstance(content, str) and content.startswith("[Request interrupted")) and not (
                isinstance(content, list) and any(isinstance(b, dict) and str(b.get("text", "")).startswith("[Request interrupted")
                                                  for b in content)):
            t["open"] = True
        else:
            t["open"] = False
        if r["type"] == "assistant" and isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    t["activity"] = {"text": describe(b), "ms": ms}
                elif isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                    t["activity"] = None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue
            text = "\n\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
        else:
            continue
        if r["type"] == "user":
            batch = prompt_messages(r, text)
            if not batch:
                continue
            if batch[-1].get("label") not in ("background task", "context compacted") and batch[-1]["role"] != "note":   # these keep the turn they arrive in
                t["turn"] = batch[-1]["role"]
            t["turn_ms"], t["activity"] = ms, None
        else:
            text = text.strip()
            if not text or text == "No response requested.":
                continue
            # end: the turn's answer, even if a hook re-prompts after it and more lines follow
            batch = [{"role": "ai", "text": text, "quiet": t["turn"] == "auto",
                      "end": (r.get("message") or {}).get("stop_reason") == "end_turn"}]
        for k, msg in enumerate(batch):
            msg.update(id=r.get("uuid", "") + (f"#{k}" if k else ""), ms=ms)
            t["msgs"].append(msg)
    del t["msgs"][:-KEEP]


def chat_lines(job_id, since):
    """The session's own transcript, read from the end and then only as it grows: lines after id `since`."""
    t = read_transcript(job_id)
    if t is None:
        return {"lines": [], "next": "", "reset": True}
    msgs = t["msgs"]
    ids = [m["id"] for m in msgs]
    if since and since in ids:
        out, reset = msgs[ids.index(since) + 1:], False
    else:
        out, reset = msgs[-150:], True
    return {"lines": out, "next": msgs[-1]["id"] if msgs else "", "reset": reset,
            "activity": t.get("activity"), "turn_ms": t.get("turn_ms", 0)}


def turn_open(job_id):
    """A reply still under way per the transcript; a stale open turn (a session closed mid-turn) counts as done."""
    t = read_transcript(job_id)
    return bool(t and t.get("open") and time.time() - t.get("last_ms", 0) / 1000 < 900)


TRANSCRIPT_LOCK = threading.Lock()


def read_transcript(job_id):
    with TRANSCRIPT_LOCK:
        return _read_transcript(job_id)


def _read_transcript(job_id):
    job = JOBS.get(job_id) or {}
    t = TRANSCRIPTS.get(job_id)
    if not t or not t["path"] or not t["path"].exists():
        path = transcript_path(job.get("session", ""))
        t = TRANSCRIPTS[job_id] = {"path": path, "offset": None, "msgs": [], "turn": "you"}
        if not path:
            return None
    size = t["path"].stat().st_size
    if t["offset"] is None or size < t["offset"]:
        t.update(offset=max(0, size - TAIL_BYTES), msgs=[], turn="you", fresh=True)
    if size > t["offset"]:
        start = t["offset"]
        with open(t["path"], "rb") as f:
            f.seek(start)
            data = f.read(size - start)
        skip = data.find(b"\n") + 1 if t.get("fresh") and start else 0   # a tail read starts mid-line
        end = data.rfind(b"\n") + 1      # leave a half-written last line for the next read
        if end > skip:
            first = t.pop("fresh", None)
            t["offset"] = start + end
            parse_rows(t, data[skip:end])
            if first and t["msgs"]:
                since = t["msgs"][0]["ms"]
                notes = [n for n in read_json(BASE / "notes" / f"{job_id}.json", []) if n.get("ms", 0) >= since]
                t["msgs"] = sorted(t["msgs"] + notes, key=lambda m: m.get("ms", 0))[-KEEP:]
    return t


def add_note(job_id, text):
    """A line the transcript doesn't carry (the phone's Stop), kept across restarts and shown in the chat now."""
    ms = int(time.time() * 1000)
    note = {"role": "note", "text": text, "id": f"note-{ms}", "ms": ms}
    with LOCK:
        notes = read_json(BASE / "notes" / f"{job_id}.json", [])[-50:]
        write_json(BASE / "notes" / f"{job_id}.json", notes + [note])
    with TRANSCRIPT_LOCK:
        t = TRANSCRIPTS.get(job_id)
        if t is not None:
            t["msgs"].append(note)


SEEN_CIDS = []   # message ids from the phone, so a retried Send is delivered once
LAST_TUNE = {}   # (job, "model"|"effort") -> last value the session reported


def session_effort(model, effort):
    """The effort a request really goes out with: hooks see the global effortLevel, but a per-model
    modelSettings entry in ~/.claude/settings.json wins over it."""
    try:
        cfg = json.loads((HOME / ".claude/settings.json").read_text())
    except (OSError, ValueError):
        return effort
    per = ((cfg.get("modelSettings") or {}).get(re.sub(r"\[.*\]$", "", model or "")) or {}).get("effortLevel")
    return per if per and (not effort or effort == cfg.get("effortLevel")) else effort


def last_tune(job_id, status, key):
    """The session's model or effort; a reloaded mod reports "" until its next request, so keep the last one seen."""
    v = status.get(key, "")
    if v:
        LAST_TUNE[(job_id, key)] = v
    return v or LAST_TUNE.get((job_id, key), "")


def queue_chat(job_id, text, cid=""):
    cid = re.sub(r"[^0-9a-z-]", "", str(cid).lower())[:40]
    if cid and cid in SEEN_CIDS:
        return {"ok": True, "message": "Sent to the session"}
    if cid:
        SEEN_CIDS.append(cid)
        del SEEN_CIDS[:-200]
    folder = BASE / "inbox" / job_id
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{int(time.time() * 1000)}.json"
    write_json(folder / name, {"text": text, "at": stamp()})
    return {"ok": True, "message": "Sent to the session"}


# MARK: HTTP

STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/manifest.json": ("manifest.json", "application/manifest+json"),
          "/sw.js": ("sw.js", "text/javascript"), "/icon.png": ("icon.png", "image/png"),
          "/slack_users.json": ("slack_users.json", "application/json")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in STATIC:
            name, ctype = STATIC[u.path]
            try:
                return self.send(200, (BASE / "static" / name).read_bytes(), ctype)
            except OSError:
                return self.send(404, {"error": "missing"})
        q = parse_qs(u.query)
        if u.path == "/api/heat-day":
            # the Mac section's chart: a battery reading a minute for 24 h, fetched only while the sheet is open
            pts = read_json(HOME / ".claude/watchers/laptop-usage/heat_hist.json", [])
            return self.send(200, {"points": [[m * 60, t] for m, t in pts]})
        if u.path == "/api/ai-trend":
            # the sheet's AI chart: corrections + steers per 100 of the user's messages, a point a week
            return self.send(200, {"weeks": ai_trend(q.get("job", [""])[0])})
        if u.path == "/api/state":
            # ui: the page's version, so an open page reloads itself after a change
            return self.send(200, {"jobs": [job_state(j) for j in CFG["jobs"]], "at": stamp(), "limits": plan_limits(), "mac": mac_state(),
                                   "ui": int((BASE / "static" / "index.html").stat().st_mtime), "pbdump": (BASE / "pbdump_on").exists(),
                                   "site": {"slack": SLACK, "default_job": CFG.get("default_job") or CFG["jobs"][0]["id"]}})
        if u.path == "/api/chat":
            job = q.get("job", [""])[0]
            if job not in JOBS:
                return self.send(404, {"error": "no such job"})
            return self.send(200, chat_lines(job, q.get("since", [""])[0]))
        if u.path == "/api/diag":
            # the page reports keyboard sizes once per opening, to tune the layout
            line = stamp() + " " + u.query[:300] + " " + (self.headers.get("User-Agent") or "")[:160] + "\n"
            d = BASE / "diag.log"
            if not d.exists() or d.stat().st_size < 200_000:
                with d.open("a") as f:
                    f.write(line)
            return self.send(200, {"ok": True})
        return self.send(404, {"error": "not found"})

    def do_POST(self):
        # a JSON body with this header needs a CORS preflight, which this server never grants: a web page
        # elsewhere can't press the buttons
        if self.headers.get("X-Laptop") != "1":
            return self.send(403, {"error": "forbidden"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        if self.path == "/api/pbdump":
            # one clipboard reading from the app, only while pbdump_on is there (I set it for one test)
            flag = BASE / "pbdump_on"
            if not flag.exists():
                return self.send(200, {"ok": False})
            flag.unlink()
            write_json(BASE / "pbdump.json", {"at": stamp(), "items": body.get("items", [])})
            return self.send(200, {"ok": True})
        job = JOBS.get(body.get("job", ""))
        if not job:
            return self.send(404, {"error": "no such job"})
        try:
            if self.path == "/api/stop":
                # the phone's Stop: the mod in that session ends the running turn, as Esc does on the laptop
                folder = BASE / "inbox" / job["id"]
                folder.mkdir(parents=True, exist_ok=True)
                write_json(folder / f"{int(time.time() * 1000)}-stop.json", {"stop": True, "at": stamp()})
                if read_json(BASE / "status" / f"{job['id']}.json", {}).get("busy"):
                    add_note(job["id"], "Interrupted")
                return self.send(200, {"ok": True, "message": "Stopping"})
            if self.path == "/api/chat":
                text = (body.get("text") or "").strip()
                return self.send(200, queue_chat(job["id"], text, body.get("cid", "")) if text else {"ok": False, "message": "Empty"})
            if self.path == "/api/action":
                result = act(job, body)
                with open(BASE / "actions.log", "a") as log:
                    log.write(json.dumps({"at": stamp(), "job": job["id"], **{k: body.get(k) for k in ("action", "id", "key", "name")},
                                          "ok": result.get("ok"), "message": result.get("message", "")[:300]}) + "\n")
                return self.send(200, result)
        except Exception as err:  # a failed button says why on the phone
            return self.send(200, {"ok": False, "message": f"{type(err).__name__}: {err}"})
        return self.send(404, {"error": "not found"})


def scheduler():
    """Sends each draft whose sendAt (local time) has come; a failure keeps the card, with the reason."""
    while True:
        time.sleep(30)
        due = time.strftime("%Y-%m-%dT%H:%M")
        for job in JOBS.values():
            for p in read_json(Path(job["watcher"]) / "pings_pending.json", []):
                at = p.get("sendAt")
                if not at or at > due or p.get("sent") or p.get("cancelled"):
                    continue
                set_ping(job, p["id"], sendAt=None)  # cleared first, so a slow send never goes twice
                try:
                    r = act(job, {"action": "send", "id": p["id"]})
                except Exception as e:  # noqa: BLE001
                    r = {"ok": False, "message": str(e)}
                if not r.get("ok"):
                    set_ping(job, p["id"], laterError=f"{at.replace('T', ' ')}: {r.get('message', 'not sent')}"[:200])


def heartbeat():
    while True:
        (BASE / "server.heartbeat").write_text(str(int(time.time())))
        time.sleep(10)


def main():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", CFG["port"]), Handler)
    except OSError:
        sys.exit(0)  # another copy holds the port
    threading.Thread(target=heartbeat, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    (BASE / "server.pid").write_text(str(os.getpid()))
    server.serve_forever()


if __name__ == "__main__":
    main()
