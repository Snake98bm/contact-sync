"""Phone alerts through ntfy (https://ntfy.sh or your own server) when the sync is on hold.

Set NTFY_URL to the topic's full URL (https://ntfy.sh/<topic>) in the stack's environment. Optional:
NTFY_TOKEN (access token for a protected topic) and APP_URL (this app's address, so tapping the alert
opens the Sync page). With no NTFY_URL nothing is sent. Alerts carry counts only, never contact names."""
import logging
import os
import time
import urllib.request

import sync

log = logging.getLogger("contact-sync")
NTFY_URL = os.environ.get("NTFY_URL", "").strip()
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "").strip()
APP_URL = os.environ.get("APP_URL", "").strip().rstrip("/")
REPEAT = 24 * 3600            # while a hold lasts, remind once a day


def on():
    return bool(NTFY_URL)


def send(title, text, tags="warning", priority="high"):
    """Post one alert. Returns None when sent, else the reason it wasn't."""
    if not NTFY_URL:
        return "no NTFY_URL set"
    hdrs = {"Title": title, "Tags": tags, "Priority": priority}
    if APP_URL:
        hdrs["Click"] = APP_URL + "/sync"
    if NTFY_TOKEN:
        hdrs["Authorization"] = "Bearer " + NTFY_TOKEN
    try:
        req = urllib.request.Request(NTFY_URL, data=text.encode("utf-8"), headers=hdrs, method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return None
    except Exception as e:                       # an alert must never break a sync run
        log.warning("ntfy alert failed: %s", e)
        return str(e)[:200]


def hold_text(hold):
    parts = [x for x in (
        f"{hold['creates']} new contact{'s' if hold['creates'] != 1 else ''} waiting to be copied" if hold["creates"] else "",
        f"{hold['deletes']} delete{'s' if hold['deletes'] != 1 else ''} waiting" if hold["deletes"] else "",
        f"{hold['work_deletes']} work-copy delete{'s' if hold['work_deletes'] != 1 else ''} waiting"
        if hold["work_deletes"] else "") if x]
    since = ""
    if hold.get("since"):
        t = time.localtime(hold["since"])
        since = time.strftime(" since %a %b ", t) + f"{t.tm_mday}, {t.tm_hour % 12 or 12}:{t.tm_min:02d} " \
            + ("AM" if t.tm_hour < 12 else "PM")
    return ("; ".join(parts) + since + ". Nothing of this kind is done until you allow it on the Sync page "
            "(“Allow exactly these and run now”).")


def after_run(now=None):
    """Called after every sync job: alert when a hold starts, then once a day while it lasts."""
    if not NTFY_URL:
        return
    now = now or time.time()
    hold = sync.on_hold()
    last = sync.meta("hold_alerted")
    if not hold:
        if last:
            sync.set_meta("hold_alerted", None)
        return
    if last and now - last < REPEAT:
        return
    if send("contact-sync: sync is on hold", hold_text(hold)) is None:
        sync.set_meta("hold_alerted", now)


FAILING_AFTER = 4 * 3600      # the sync is on but no run ended well for this long


def problems(now=None):
    """What keeps the sync or the nightly backup from working, in a few words each (counts only, no names)."""
    import google
    import msgraph
    import store
    now = now or time.time()
    out = []
    s = store.load_settings()
    if s.get("sync_enabled"):
        for label, st in (("Microsoft 365", msgraph.status()), ("Google", google.status())):
            if st.get("state") != "ok":
                out.append(f"{label} sign-in needs attention ({st.get('state')}): sign in again on the Dashboard")
        good = store.q("SELECT MAX(finished) AS t FROM sync_runs WHERE finished IS NOT NULL AND "
                       "(error IS NULL OR error='')")[0]["t"]
        first = store.q("SELECT MIN(started) AS t FROM sync_runs")[0]["t"]
        if first and now - (good or first) > FAILING_AFTER:
            out.append(f"no sync run has ended without an error for {int((now - (good or first)) // 3600)} hours")
    if s.get("backup_enabled"):
        last = store.q("SELECT error, started FROM runs ORDER BY id DESC LIMIT 1")
        if last and last[0]["error"] and now - (last[0]["started"] or 0) < 2 * 86400:
            out.append("the last nightly backup failed: " + str(last[0]["error"])[:120])
    if store.DAMAGED:
        out.append("a settings file could not be read: defaults are in use")
    return out


def check_health(now=None):
    """Called by the scheduler: alert when something stops the sync or backup, then once a day (or when what is
    wrong changes) while it lasts."""
    if not NTFY_URL:
        return
    now = now or time.time()
    found = problems(now)
    last = sync.meta("health_alerted") or {}
    if not found:
        if last:
            sync.set_meta("health_alerted", None)
        return
    text = "; ".join(found)
    if last and last.get("text") == text and now - last.get("t", 0) < REPEAT:
        return
    if send("contact-sync needs attention", text + ".") is None:
        sync.set_meta("health_alerted", {"t": now, "text": text})
