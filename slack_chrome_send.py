#!/usr/bin/python3
"""slack_chrome_send.py <slack url> <text file> [--html <html file>] [attachment ...]: posts as the user from a Chrome app.slack.com tab.

The tab is driven like a person would: it opens the conversation (or thread), pastes the text and files into the
message box (a synthetic paste, the system clipboard is never touched) and clicks Send. Needs Chrome's
View > Developer > Allow JavaScript from Apple Events and a signed-in app.slack.com tab. Prints JSON {ok, message}.
"""
import base64
import json
import os
import re
import subprocess
import sys
import time

CHUNK = 200_000  # base64 characters per JavaScript call
MAX_FILE = 25 * 1024 * 1024

FIND_TAB = '''on run argv
  set needle to item 1 of argv
  tell application "Google Chrome"
    repeat with w in windows
      repeat with t in tabs of w
        if URL of t contains needle then return (id of w as text) & " " & (id of t as text)
      end repeat
    end repeat
  end tell
  return ""
end run'''
# Used only when no Slack tab is open: one new tab in the front window (pin it; it is reused from then on).
OPEN_TAB = '''on run argv
  tell application "Google Chrome"
    if (count of windows) is 0 then make new window
    set t to make new tab at end of tabs of window 1 with properties {URL:item 1 of argv}
    return (id of window 1 as text) & " " & (id of t as text)
  end tell
end run'''
# Chrome all but stops a background tab (no frames, timers slowed), so Slack there never shows the sent
# message or its preview: the Slack tab becomes the window's active tab for the send, then the user's tab
# comes back. Chrome itself is not brought forward, and nothing switches while the user is in Chrome.
SHOW_TAB = '''on run argv
  tell application "Google Chrome"
    set w to window id ((item 1 of argv) as integer)
    set prevId to id of active tab of w
    set i to 0
    repeat with t in tabs of w
      set i to i + 1
      if (id of t as text) is (item 2 of argv) then set active tab index of w to i
    end repeat
    return prevId as text
  end tell
end run'''
RESTORE = []

AWAKE = ('if(!window.__awake){window.__awake=1;'
         'Object.defineProperty(document,"visibilityState",{get:()=>"visible",configurable:true});'
         'Object.defineProperty(document,"hidden",{get:()=>false,configurable:true});'
         'document.hasFocus=()=>true;document.dispatchEvent(new Event("visibilitychange"));'
         'window.dispatchEvent(new Event("focus"));}')
GO = '''on run argv
  tell application "Google Chrome" to set URL of tab id ((item 2 of argv) as integer) of window id ((item 1 of argv) as integer) to item 3 of argv
end run'''
JS = '''on run argv
  tell application "Google Chrome" to return (execute tab id ((item 2 of argv) as integer) of window id ((item 1 of argv) as integer) javascript (item 3 of argv))
end run'''


def osa(script, *args):
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", script, *args], capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Chrome did not answer in 20 s")
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or "osascript failed")
    return r.stdout.strip()


def web_url(url):
    """https://<ws>.slack.com/archives/<C>[/p<ts>][?thread_ts=<ts>] -> (app.slack.com client URL, thread ts or "")"""
    m = re.match(r"https://([a-z0-9-]+)\.slack\.com/archives/([A-Z0-9]+)(?:/p(\d{10})(\d{6}))?", url)
    if not m:
        raise RuntimeError("not a Slack conversation link: " + url)
    state = json.load(open(os.path.expanduser("~/Library/Application Support/Slack/storage/root-state.json")))
    team = next((k for k, v in (state.get("workspaces") or {}).items()
                 if isinstance(v, dict) and v.get("domain") == m.group(1)), None)
    if not team:
        raise RuntimeError("no Slack workspace " + m.group(1))
    chan = m.group(2)
    thread = (re.search(r"thread_ts=([\d.]+)", url) or [None, ""])[1]
    if not thread and m.group(3):
        thread = f"{m.group(3)}.{m.group(4)}"
    base = f"https://app.slack.com/client/{team}/{chan}"
    return (f"{base}/thread/{chan}-{thread}" if thread else base), thread


BOX = r'''(function(){
  var want = %s;
  var boxes = Array.prototype.slice.call(document.querySelectorAll('[data-qa="message_input"] [contenteditable="true"]'));
  var box = boxes.filter(function(b){
    var l = (b.getAttribute("aria-label") || "");
    return want ? /thread/i.test(l) : !/thread/i.test(l);
  })[0];
  window.__box = box || null;
  if (!box) return "none";
  return box.innerText.trim() ? "busy:" + box.innerText.trim().slice(0, 80) : "ready";
})();'''

# files and text go in two pastes: one paste holding both made Slack keep the files and drop the text
PASTE_FILES = r'''(function(){
  var box = window.__box; if (!box) return "no box";
  box.focus();
  var dt = new DataTransfer();
  (window.__up || []).forEach(function(f){
    var bin = atob(f.b64), bytes = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    dt.items.add(new File([bytes], f.name, {type: f.type}));
  });
  box.dispatchEvent(new ClipboardEvent("paste", {clipboardData: dt, bubbles: true, cancelable: true}));
  window.__up = [];
  return "pasted";
})();'''

PASTE_TEXT = r'''(function(){
  var box = window.__box; if (!box) return "no box";
  box.focus();
  var dt = new DataTransfer();
  dt.setData("text/plain", %s);
  if (%s) dt.setData("text/html", %s);
  box.dispatchEvent(new ClipboardEvent("paste", {clipboardData: dt, bubbles: true, cancelable: true}));
  return "pasted";
})();'''

# the messages pane that holds the box (main view or thread): its message keys are Slack timestamps
KEYS = r'''(function(){
  var box = window.__box; if (!box) return "[]";
  var pane = box;
  while (pane && !pane.querySelector('[data-item-key]')) pane = pane.parentElement;
  window.__pane = pane;
  if (!pane) return "[]";
  return JSON.stringify(Array.prototype.map.call(pane.querySelectorAll('[data-item-key]'), function(e){ return e.getAttribute('data-item-key'); }));
})();'''

# Slack draws only the messages near the scroll position, and a tab left scrolled up keeps the newest out
# of the page: scroll each message list (main view, thread) to its bottom first
SCROLL_DOWN = r'''(function(){
  var done = [];
  Array.prototype.forEach.call(document.querySelectorAll('[data-item-key]'), function(it){
    var e = it.parentElement;
    while (e && !(e.scrollHeight > e.clientHeight + 20)) e = e.parentElement;
    if (e && done.indexOf(e) < 0) { e.scrollTop = e.scrollHeight; done.push(e); }
  });
  return done.length;
})();'''
# every message id on the page (main view and thread), for finding the one just sent
ALL_KEYS = r'''JSON.stringify(Array.prototype.map.call(document.querySelectorAll('[data-item-key]'), function(e){ return e.getAttribute('data-item-key'); }));'''

# link previews (Slack, Jira, GitHub unfurls) come a few seconds after sending: remove each one
UNFURL = r'''(function(){
  var modal = document.querySelector('.c-sk-modal [data-qa="dialog_go"], .ReactModal__Content [data-qa="dialog_go"]');
  if (modal && /preview/i.test((modal.closest('.c-sk-modal, .ReactModal__Content') || {}).innerText || "")) { modal.click(); return "confirmed"; }
  var item = document.querySelector('[data-item-key="' + %s + '"]');
  if (!item) return "no message";
  var b = item.querySelector('[data-qa="message_attachment_v3_delete_button"]');
  if (!b) return "none";
  b.click(); return "clicked";
})();'''

# the send button sits in the same composer as the box
COMPOSER = r'''var box = window.__box; if (!box) return "no box";
  var root = box.closest('[data-qa="message_input"]');
  while (root && !root.querySelector('[data-qa="texty_send_button"]')) root = root.parentElement;
  var send = root ? root.querySelector('[data-qa="texty_send_button"]') : null;'''

STATE = r'''(function(){
  ''' + COMPOSER + r'''
  var uploading = !!(root && root.querySelector('[role="progressbar"], [data-qa*="progress"]'));
  return JSON.stringify({text: box.innerText.trim().slice(0, 200), send: !!send, uploading: uploading,
    disabled: send ? (send.getAttribute("aria-disabled") === "true" || send.disabled) : true});
})();'''

CLICK = r'''(function(){
  ''' + COMPOSER + r'''
  if (!send) return "no send";
  send.click(); return "clicked";
})();'''


def main():
    if len(sys.argv) < 3:
        return {"ok": False, "message": "usage: slack_chrome_send.py <slack url> <text file> [attachment ...]"}
    (target, thread), text = web_url(sys.argv[1]), open(sys.argv[2], encoding="utf-8").read().strip()
    rest = sys.argv[3:]
    html = ""
    if rest[:1] == ["--html"]:
        html, rest = open(rest[1], encoding="utf-8").read(), rest[2:]
    files = rest
    for f in files:
        if not os.path.isfile(f) or os.path.getsize(f) > MAX_FILE:
            return {"ok": False, "message": f"attachment missing or over 25 MB: {f}"}
    if not text and not files:
        return {"ok": False, "message": "nothing to send"}
    team = target.split("/client/")[1].split("/")[0]
    where = osa(FIND_TAB, "app.slack.com/client/" + team)
    prev = ""
    if where:
        w, t = where.split()
        prev = osa(JS, w, t, "location.href")
        # navigate from inside the page: setting the tab's URL from outside brings Chrome forward
        osa(JS, w, t, "window.__old=1;location.href=" + json.dumps(target) + ";1")
    else:
        w, t = osa(OPEN_TAB, target).split()

    def js(code):
        # a background tab is "hidden"; Slack keeps its message list updated only if it thinks it is seen
        return osa(JS, w, t, AWAKE + code)

    if "Google Chrome" not in osa("return (path to frontmost application as text)"):
        prev_tab = osa(SHOW_TAB, w, t)
        if prev_tab != t:
            RESTORE.append((w, prev_tab))

    chan = target.split("/client/")[1].split("/")[1]
    state = "none"
    for _ in range(80):
        time.sleep(0.5)
        try:
            if chan in js("window.__old ? '' : location.href"):
                state = js(BOX % ("true" if thread else "false"))
                if state != "none":
                    break
        except RuntimeError:
            pass
    if state == "none":
        where = js("location.href")
        if "signin" in where or "slack.com/client" not in where:
            return {"ok": False, "message": "Slack in Chrome is not signed in"}
        return {"ok": False, "message": "Slack's message box did not show up (signed in?)"}
    if state.startswith("busy:"):
        return {"ok": False, "message": "the message box already has text, nothing sent: " + state[5:]}
    js("window.__up = []; 1;")
    for f in files:
        b64 = base64.b64encode(open(f, "rb").read()).decode()
        ext = os.path.splitext(f)[1].lower()
        mime = {".csv": "text/csv", ".pdf": "application/pdf", ".txt": "text/plain", ".png": "image/png",
                ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}.get(ext, "application/octet-stream")
        js("window.__b = ''; 1;")
        for i in range(0, len(b64), CHUNK):
            js("window.__b += %s; 1;" % json.dumps(b64[i:i + CHUNK]))
        js("window.__up.push({name: %s, type: %s, b64: window.__b}); window.__b = ''; 1;"
           % (json.dumps(os.path.basename(f)), json.dumps(mime)))
    before = set(json.loads(js(KEYS)))

    def ready():
        last = {}
        for _ in range(120):  # uploads can take a while
            time.sleep(0.5)
            last = json.loads(js(STATE))
            if last.get("send") and not last.get("disabled") and not last.get("uploading"):
                return None
        return last

    if files:
        js(PASTE_FILES)
        stuck = ready()
        if stuck is not None:
            return {"ok": False, "message": "the files never finished uploading, nothing sent: " + json.dumps(stuck)}
    if text:
        js(PASTE_TEXT % (json.dumps(text), "true" if html else "false", json.dumps(html)))
        stuck = ready()
        if stuck is not None or not json.loads(js(STATE)).get("text"):
            return {"ok": False, "message": "the text did not reach Slack's box, nothing sent"}
    time.sleep(1.0)
    clicked_at = time.time() - 15  # Slack message ids are epoch seconds: the new one is newer than this
    js(CLICK)
    sent = False
    for _ in range(20):
        time.sleep(0.5)
        if not json.loads(js(STATE)).get("text"):
            sent = True
            break
    if not sent:
        return {"ok": False, "message": "clicked Send but the box still has text; check Slack"}

    # the message is out: finding and clearing its preview gets 60 s at most, then the send still counts
    until = time.time() + 60

    def find_new():
        try:
            js(SCROLL_DOWN)
            time.sleep(0.3)
            keys = json.loads(js(ALL_KEYS))
        except RuntimeError:
            return ""
        return max((k for k in keys if k not in before and re.fullmatch(r"\d+\.\d+", k) and float(k) >= clicked_at),
                   key=float, default="")

    def reload_page():
        # a tab hidden for a while stops updating its message list; a fresh load shows the latest messages
        js("window.__old=1;location.reload();1")
        for _ in range(40):
            if time.time() > until:
                return
            time.sleep(0.5)
            try:
                if js("window.__old ? '' : String(document.querySelectorAll('[data-item-key]').length)") not in ("", "0"):
                    return
            except RuntimeError:
                pass

    new = ""
    for i in range(40):
        new = find_new()
        if new or time.time() > until:
            break
        if i == 12:
            reload_page()
        time.sleep(0.5)
    removed = 0
    links = bool(re.search(r"https?://|atlassian|github", text))

    def sweep(seconds):
        found = 0
        quiet = time.time() + seconds
        while time.time() < min(quiet, until):
            try:
                js(SCROLL_DOWN)
                r = js(UNFURL % json.dumps(new))
                if r == "clicked":
                    time.sleep(0.8)
                    if js(UNFURL % json.dumps(new)) == "confirmed":
                        found += 1
                    quiet = time.time() + 4
            except RuntimeError:
                pass
            time.sleep(0.7)
        return found

    if new and links:
        removed = sweep(20)  # unfurls can take 10+ s (slack.com did); stop after 20 s with none
        if not removed and time.time() < until - 10:
            reload_page()  # the preview may have come while the list was stale: look once more on a fresh load
            removed = sweep(6)
    if prev and prev.split("?")[0] != target:
        try:
            js("location.href=" + json.dumps(prev) + ";1")
        except RuntimeError:
            pass
    return {"ok": True, "message": "sent in Slack", "thread": thread, "ts": new, "previews_removed": removed}


if __name__ == "__main__":
    try:
        out = main()
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "message": str(e)}
    for w_id, tab_id in RESTORE:
        try:
            osa(SHOW_TAB, w_id, tab_id)
        except RuntimeError:
            pass
    print(json.dumps(out))
    try:  # one line per send, to see later what happened (no message text)
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp", "slack_send.log"), "a") as log:
            log.write(time.strftime("%Y-%m-%d %H:%M:%S ") + json.dumps(out) + "\n")
    except OSError:
        pass
    sys.exit(0 if out["ok"] else 1)
