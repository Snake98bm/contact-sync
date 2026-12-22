"""Two-way sync between Microsoft 365 and Google.

Start: every person matched one-to-one (same email or phone with a matching name) becomes a
*link*, holding what each side looked like after the last sync (its "base"). Every contact that
exists at that moment is marked *seen*: one-sided contacts and duplicates are left alone for the
cleanup, and only contacts added later count as new.

Each run reads both accounts and, per link:
- changed on one side since the base: the changed fields are copied to the other side;
- changed on both: merged field by field; where both changed the same field differently, the
  newer edit wins and the losing value goes to the conflict log;
- emails, phones and addresses are lists: the side that receives a list keeps entries of its own that
  the other side never had (Outlook holds 3 emails and one address of a kind, Google more), so copying
  an edit, or settling a conflict, never deletes them;
- gone from one side: confirmed with a direct read (Google's list can lag; Outlook keeps deleted
  contacts in Deleted Items), then the other copy is deleted. Both sides go to the recycle bin.
  More than `sync_max_deletes` in one run stops the deletes until you allow them on the Sync page.
  Not when the same person is still on that side under another id (Outlook gives a contact a new id
  when it moves to another folder; a contact deleted and typed in again is a new one too): then the
  link moves to that copy and nothing is deleted.
- a write that fails leaves the link as it was, so the next run sees the change again and retries.
New contacts are created on the other side, or linked when a matching unlinked contact is there.
Every write goes through writer.py: the write mode applies ("test" = only "Contact-Sync Test..."
contacts sync) and every change keeps a copy first.

One-way (ONE_WAY=microsoft-to-google, e.g. a work account): Microsoft 365 is only read. At the start only
the Google contacts are marked seen, so every Microsoft 365 contact is copied to Google (or linked to the
same person there). Changes and deletes in Microsoft 365 go to Google; changes in Google stay there until
that field changes in Microsoft 365; a contact deleted in Google is just unlinked (not recreated); contacts
new in Google are left alone.
"""
import json
import logging
import threading
import time

import addr
import backup
import clean
import google
import model
import msgraph
import net
import par
import store
import writer

log = logging.getLogger("sync")
SIDES = ("microsoft", "google")
OTHER = {"microsoft": "google", "google": "microsoft"}
LABEL = {"microsoft": "Microsoft 365", "google": "Google"}


def one_way():
    return "microsoft" in net.READ_ONLY_SIDES

SCHEMA = """
CREATE TABLE IF NOT EXISTS links(
  id INTEGER PRIMARY KEY, ms_id TEXT UNIQUE, g_id TEXT UNIQUE, name TEXT,
  base_ms TEXT, base_g TEXT, raw_ms TEXT, raw_g TEXT, upd_ms TEXT, upd_g TEXT, synced REAL);
CREATE TABLE IF NOT EXISTS seen(side TEXT, id TEXT, ts REAL, PRIMARY KEY(side, id));
CREATE TABLE IF NOT EXISTS conflicts(
  id INTEGER PRIMARY KEY, ts REAL, link_id INTEGER, name TEXT, field TEXT,
  kept_side TEXT, kept_value TEXT, lost_side TEXT, lost_value TEXT);
CREATE TABLE IF NOT EXISTS sync_runs(
  id INTEGER PRIMARY KEY, started REAL, finished REAL, trigger TEXT, linked INTEGER,
  created INTEGER DEFAULT 0, updated INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0,
  linked_new INTEGER DEFAULT 0, conflicts INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0,
  blocked TEXT, error TEXT, log TEXT);
CREATE TABLE IF NOT EXISTS sync_meta(key TEXT PRIMARY KEY, value TEXT);
"""

_lock = threading.Lock()
state = {"running": False, "step": ""}


def init():
    with store.connect() as db:
        upgrade = not db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_meta'").fetchone()
        db.executescript(SCHEMA)
        cols = {r[1] for r in db.execute("PRAGMA table_info(seen)")}
        if "fp" not in cols:
            db.execute("ALTER TABLE seen ADD COLUMN fp TEXT")
        if upgrade and db.execute("SELECT COUNT(*) FROM links").fetchone()[0]:
            # a database from before 0.18.0 that was started (it has links): it counts as started
            db.execute("INSERT OR IGNORE INTO sync_meta(key, value) VALUES('started', ?)", (str(time.time()),))


def meta(key, default=None):
    r = store.q("SELECT value FROM sync_meta WHERE key=?", (key,))
    return json.loads(r[0]["value"]) if r else default


def set_meta(key, value):
    if value is None:
        store.x("DELETE FROM sync_meta WHERE key=?", (key,))
    else:
        store.x("INSERT INTO sync_meta(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))


def identity():
    """Who is signed in on each side now: {"microsoft": {"id", "email"}, "google": {"id", "email"}} (parts may be
    None for sign-ins from older versions)."""
    t = store.load_tokens()
    ms, g = t.get("microsoft") or {}, t.get("google") or {}
    low = lambda s: (s or "").strip().lower() or None
    return {"microsoft": {"id": ms.get("user_id"), "email": low(ms.get("account"))},
            "google": {"id": g.get("person"), "email": low(g.get("account"))}}


def same_account(a, b):
    """False only when both are known and differ (by id when both have one, else by email)."""
    if a.get("id") and b.get("id"):
        return a["id"] == b["id"]
    if a.get("email") and b.get("email"):
        return a["email"] == b["email"]
    return True


def check_accounts(key="accounts", sides=SIDES):
    """The links were made with certain accounts. Another account signed in (another Microsoft sign-in, or
    Google after 'Forget Google sign-in') would take every linked contact for deleted, or copy a whole other
    address book across: refuse, nothing changed. Parts not known yet are filled in."""
    now, kept = identity(), meta(key, {}) or {}
    for side in sides:
        was = kept.get(side) or {}
        if not same_account(was, now[side]):
            raise RuntimeError(f"The {LABEL[side]} account signed in now ({now[side].get('email') or 'unknown'}) is "
                               f"not the one the sync links were made with ({was.get('email') or 'unknown'}). "
                               "Nothing was changed. Sign in with that account again.")
        kept[side] = {k: was.get(k) or now[side].get(k) for k in ("id", "email")}
    set_meta(key, kept)


def started():
    """'Start syncing' was completed for THIS database. Without it a run would take the whole address book
    for new (an empty or replaced database file, a start cut off part-way) and copy and double it."""
    return bool(store.q("SELECT 1 FROM sync_meta WHERE key='started'"))


# ---------- small helpers ----------

COL = {"microsoft": ("ms_id", "base_ms", "raw_ms", "upd_ms"), "google": ("g_id", "base_g", "raw_g", "upd_g")}


def common(side, raw, group_names=None):
    return model.from_graph(raw) if side == "microsoft" else model.from_people(raw, group_names or {})


def rec_of(side, raw):
    return model.editable(common(side, raw))


def updated_of(side, raw):
    return raw.get("lastModifiedDateTime", "") if side == "microsoft" else common(side, raw)["updated"]


def _when(stamp):
    """'2026-11-17T16:52:36Z' / '2026-11-17T16:52:36.613131Z' -> datetime, for comparing the two sides
    (compared as text, '.613Z' would sort before 'Z')."""
    import datetime as dt
    try:
        return dt.datetime.fromisoformat((stamp or "").replace("Z", "+00:00"))
    except ValueError:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def _norm(field, v):
    """For deciding whether two sides changed a field to the same thing."""
    if field == "emails":
        return sorted(e.strip().lower() for e in v or [])
    if field == "phones":
        return sorted(clean.norm_phone(p["value"])[0] or p["value"] for p in v or [])
    if field == "addr":
        return sorted(model.addr_line(a).lower() for a in v or [])
    return " ".join(str(v or "").split()).lower()


LIST_FIELDS = ("emails", "phones", "addr")


def _item_key(field, x, region="US"):
    """What makes two entries of a list the same one: the address of an email, the number of a phone
    (however it is written), the street of an address."""
    if field == "emails":
        return clean.norm_email(x)
    if field == "phones":
        v = x.get("value") or ""
        return clean.norm_phone(v, region)[0] or "".join(ch for ch in v if ch.isdigit()) or " ".join(v.split()).lower()
    return addr.street_key(x) or model.addr_line(x).lower()


def _own(field, sent, sender_base, mine, region="US"):
    """What the receiving side keeps of an email or phone list copied to it: its own entries that the
    sending side never had. Outlook holds 3 emails and 5 phones, Google more, and an edit of that field in
    one account must not delete what the other account never had room for."""
    theirs = list(sender_base or []) + list(sent or [])
    had = {_item_key(field, x, region) for x in theirs}
    return [x for x in mine or [] if _item_key(field, x, region) not in had]


def _addr_kind(a):
    return a.get("type") if a.get("type") in model.GRAPH_ADDR else "other"


def _copied_addr(sent, sender_base, mine):
    """Addresses are copied kind by kind (home, work, other). A kind whose addresses did not change on the
    sending side stays exactly as the receiving side has it (0.17.0 replaced it, and an address only that
    account had was gone from both). For a changed kind the sender's addresses go over, the receiving
    address that was the sender's old one (same street) is replaced, and any other one of its own stays."""
    line = lambda lst: sorted(model.addr_line(a).lower() for a in lst)
    out = []
    for kind in model.GRAPH_ADDR:
        now = [a for a in sent or [] if _addr_kind(a) == kind]
        was = [a for a in sender_base or [] if _addr_kind(a) == kind]
        own = [a for a in mine or [] if _addr_kind(a) == kind]
        if sender_base is not None and line(now) == line(was):
            out += own or now                   # the sender did not touch this kind: leave it as it is here
            continue
        gone = {_item_key("addr", a) for a in was + now}
        out += now + [a for a in own if _item_key("addr", a) not in gone]
    return out


def _fit_outlook(field, lst, own):
    """Outlook has room for 3 emails, one mobile, 2 home and 2 business phones. When the list it receives is
    longer, drop entries the other account keeps anyway (from the end) rather than Outlook's own ones, which
    exist nowhere else (0.17.0 pushed those out, and they were gone from both accounts)."""
    own = [x for x in own if any(x is y for y in lst)]
    lost = lambda l: sum(1 for x in own if not any(x is k for k in model.outlook_fit(field, l)))
    out = list(lst)
    for x in reversed(list(lst)):
        if not lost(out):
            break
        if any(x is y for y in own):
            continue
        trial = [y for y in out if y is not x]
        if lost(trial) < lost(out):
            out = trial
    return out


def _copied(field, sent, sender_base, mine, region="US", to_side=None):
    """The value the receiving side gets for a field that changed on the other side: that value, and for
    a list also the receiving side's own entries (see _own, _copied_addr)."""
    if field not in LIST_FIELDS:
        return sent
    if field == "addr":
        return _copied_addr(sent, sender_base, mine)
    own = _own(field, sent, sender_base, mine, region)
    out = list(sent or []) + own
    return _fit_outlook(field, out, own) if to_side == "microsoft" else out


def is_test(name):
    return (name or "").startswith(writer.TEST_PREFIX)


def link_pairs():
    """(ms_id, g_id) of every complete link."""
    return [(lk["ms_id"], lk["g_id"]) for lk in store.q("SELECT ms_id, g_id FROM links") if lk["ms_id"] and lk["g_id"]]


def links():
    return store.q("SELECT * FROM links")


def enabled():
    return bool(store.load_settings().get("sync_enabled"))


def _save_link(link_id, side, raw):
    id_col, base_col, raw_col, upd_col = COL[side]
    store.x(f"UPDATE links SET {id_col}=?, {base_col}=?, {raw_col}=?, {upd_col}=?, synced=? WHERE id=?",
            (_id(side, raw), json.dumps(rec_of(side, raw)), json.dumps(raw), updated_of(side, raw), time.time(), link_id))


def _id(side, raw):
    return raw.get("id") if side == "microsoft" else raw.get("resourceName")


def _new_link(ms_raw, g_raw):
    """Link two copies (or refresh the link if one of them is linked already)."""
    name = common("microsoft", ms_raw)["name"] or common("google", g_raw)["name"]
    old = store.q("SELECT id FROM links WHERE ms_id=? OR g_id=?", (ms_raw["id"], g_raw["resourceName"]))
    if old:
        lid = old[0]["id"]
        store.x("UPDATE links SET ms_id=?, g_id=?, name=? WHERE id=?", (ms_raw["id"], g_raw["resourceName"], name, lid))
    else:
        lid = store.x("INSERT INTO links(ms_id, g_id, name) VALUES(?,?,?)", (ms_raw["id"], g_raw["resourceName"], name))
    _save_link(lid, "microsoft", ms_raw)
    _save_link(lid, "google", g_raw)
    for side, raw in (("microsoft", ms_raw), ("google", g_raw)):
        store.x("INSERT OR IGNORE INTO seen(side, id, ts) VALUES(?,?,?)", (side, _id(side, raw), time.time()))
    return lid


def _restore_bases(lk):
    """Put a link's saved state back to `lk` (the row as it was read at the start of the run)."""
    store.x("UPDATE links SET base_ms=?, base_g=?, raw_ms=?, raw_g=?, upd_ms=?, upd_g=?, synced=? WHERE id=?",
            (lk["base_ms"], lk["base_g"], lk["raw_ms"], lk["raw_g"], lk["upd_ms"], lk["upd_g"], lk["synced"],
             lk["id"]))


def _same_name(a, b):
    """Two copies carry the same name: both have none, or the names match. A contact with a name and one
    without are not taken for the same person here (a bare phone number is not “Jane Example”)."""
    ka, kb = clean.name_key(a), clean.name_key(b)
    return ka == kb or bool(ka and kb and clean.same_person_name(a, b))


def _relink(gone, data, names, c, lines):
    """Links whose copy on one side is gone although the same person is still in that account under
    another id: Outlook gives a contact a new id when it is moved to another folder, and a contact that
    was deleted and typed in again is a new one too. Deleting the other account's copy would then take
    the person out of both accounts, so the link moves to the copy that is there and nothing is deleted.
    The same person = an unlinked contact that is exactly what the gone copy was at the last sync, or one
    that shares an email or phone with it and carries the same name. Returns the ids of those links."""
    todo = [(lk, m[0]) for lk, m in gone if len(m) == 1]
    if not todo:
        return set()
    region = store.load_settings().get("default_region", "US")
    linked = {(s, lk[COL[s][0]]) for lk in links() for s in SIDES}
    pool, kept = {}, set()
    for lk, side in todo:
        if side not in pool:            # every unlinked contact on that side, worked out once
            pool[side] = [(cid, raw, common(side, raw, names)) for cid, raw in data[side].items()
                          if (side, cid) not in linked]
        free = [x for x in pool[side] if (side, x[0]) not in linked]
        base = json.loads(lk[COL[side][1]] or "{}")
        hit = next((x for x in free if any(base.values()) and model.editable(x[2]) == base), None)
        if hit is None:
            keep, old_raw = OTHER[side], json.loads(lk[COL[side][2]] or "{}")
            old = common(side, old_raw, names) if _id(side, old_raw) else \
                common(keep, data[keep][lk[COL[keep][0]]], names)
            keys = clean.keys(old, region)
            same = [x for x in free if keys & clean.keys(x[2], region) and _same_name(old, x[2])]
            hit = max(same, key=lambda x: x[2].get("updated") or "", default=None)
        if hit is None:
            continue
        cid, raw, _ = hit
        _save_link(lk["id"], side, raw)
        store.x("INSERT OR IGNORE INTO seen(side, id, ts) VALUES(?,?,?)", (side, cid, time.time()))
        linked.add((side, cid))
        kept.add(lk["id"])
        c["linked_new"] += 1
        why = "moved to another folder, or added again" if side == "microsoft" else "added again"
        lines.append(f"Kept “{lk['name']}”: it is still in {LABEL[side]} under a new id ({why}), so the link "
                     "moved to that copy and nothing was deleted")
    return kept


# ---------- reading ----------

def _fetch():
    items, folders = msgraph.fetch_all()
    people, groups = google.fetch_all()
    folder_ids = {f["id"] for f in folders} | {c.get("parentFolderId") for c in items if c.get("parentFolderId")}
    names = {g["resourceName"]: g.get("formattedName") or g.get("name") for g in groups}
    return {"microsoft": {c["id"]: c for c in items}, "google": {p["resourceName"]: p for p in people}}, folder_ids, names


def _fp(raw):
    """What an Outlook contact holds, as a short fingerprint: it gets a new id when it is moved to another
    folder, and this finds the seen contact it was."""
    import hashlib
    return hashlib.sha1(json.dumps(rec_of("microsoft", raw), sort_keys=True).encode()).hexdigest()[:20]


def _follow_moves(data):
    """Seen Outlook contacts that vanished while an unseen one with the same content appeared: moved to
    another folder (new id). The new id is seen too, so the run does not copy it as new (0.17.0 copied
    one-sided contacts that the start had left alone)."""
    rows = store.q("SELECT id, fp FROM seen WHERE side='microsoft'")
    seen_ids = {r["id"] for r in rows}
    vanished = {}
    for r in rows:
        if r["id"] not in data["microsoft"] and r["fp"]:
            vanished.setdefault(r["fp"], []).append(r["id"])
    now = time.time()
    for cid, raw in data["microsoft"].items():
        if cid in seen_ids:
            continue
        fp = _fp(raw)
        if vanished.get(fp):
            old = vanished[fp].pop()
            store.x("UPDATE seen SET id=?, ts=? WHERE side='microsoft' AND id=?", (cid, now, old))
    present = [(_fp(raw), cid) for cid, raw in data["microsoft"].items()]
    with store.connect() as db:                       # keep the fingerprints current
        db.executemany("UPDATE seen SET fp=? WHERE side='microsoft' AND id=?", present)


def really_gone(side, cid, folder_ids):
    """The list says it's gone: check directly. Returns the raw copy if it still exists, else None.
    Outlook: a deleted contact sits in Deleted Items, outside every contact folder.
    Google: the list can lag behind; a trashed contact reads as not found or deleted."""
    try:
        if side == "microsoft":
            raw = msgraph.get_contact(cid)
            return raw if raw.get("parentFolderId") in folder_ids else None
        raw = google.get_person(cid)
        return None if (raw.get("metadata") or {}).get("deleted") else raw
    except net.HttpError as e:
        if e.status in (404, 410):
            return None
        raise


# ---------- start ----------

def start():
    """Link every one-to-one match and mark everything that exists now as seen, then turn sync on."""
    with _lock:
        if started():
            raise writer.Refused("Sync was already started. Pause and resume it instead.")
        data, _, names = _fetch()
        contacts = [common(s, raw, names) for s in SIDES for raw in data[s].values()]
        report = clean.analyse(contacts, store.load_settings().get("default_region", "US"))
        n = 0
        for p in report["people"]:
            if p["ms"] == 1 and p["google"] == 1:
                ms = next(c for c in p["members"] if c["side"] == "microsoft")
                g = next(c for c in p["members"] if c["side"] == "google")
                if not clean.same_person_name(ms, g):
                    continue                    # names differ: left for the Cleanup page
                _new_link(data["microsoft"][ms["id"]], data["google"][g["id"]])
                n += 1
        now = time.time()
        with store.connect() as db:
            # one-way: Microsoft 365 contacts stay unseen, so the first run copies (or links) every one of them
            seen_sides = ("google",) if one_way() else SIDES
            db.executemany("INSERT OR IGNORE INTO seen(side, id, ts) VALUES(?,?,?)",
                           [(s, cid, now) for s in seen_sides for cid in data[s]])
            db.executemany("UPDATE seen SET fp=? WHERE side='microsoft' AND id=?",
                           [(_fp(raw), cid) for cid, raw in data["microsoft"].items()])
            # in the same transaction as the seen rows: only a start that got this far counts
            db.execute("INSERT OR REPLACE INTO sync_meta(key, value) VALUES('started', ?)", (json.dumps(now),))
            db.execute("INSERT OR REPLACE INTO sync_meta(key, value) VALUES('accounts', ?)",
                       (json.dumps(identity()),))
        s = store.load_settings()
        s["sync_enabled"] = True
        store.save_settings(s)
        log.info("sync started: %d linked, %d contacts seen", n, sum(len(data[x]) for x in SIDES))
        return n


# ---------- a run ----------

def run(trigger="schedule", allow_deletes=False):
    """One sync pass. Returns the run row id."""
    if writer.busy.get("cleanup"):
        log.info("sync run skipped: the cleanup is running")
        return None
    if not _lock.acquire(blocking=False):
        return None
    try:
        writer.busy["sync"] = True
        state.update(running=True, step="Reading both accounts")
        rid = store.x("INSERT INTO sync_runs(started, trigger) VALUES(?,?)", (time.time(), trigger))
        return _run(rid, trigger, allow_deletes)
    finally:
        # always, whatever the database does (a full disk made 0.17.0 look busy until a restart)
        state.update(running=False, step="")
        writer.busy["sync"] = False
        backup.drop_cache()
        _lock.release()


def _names(items, n=None):
    """Every name by default: the Allow button allows exactly what was listed, so nothing may be left out."""
    names = [f"“{x}”" for x in items]
    if n is None or len(names) <= n:
        return ", ".join(names)
    return ", ".join(names[:n]) + f" and {len(names) - n} more"


def held_key():
    """A short fingerprint of everything on hold. The Sync page sends it with “Allow exactly these”, and the
    allow is refused when the hold changed since the page was loaded (a run in between held other contacts)."""
    import hashlib
    parts = [json.dumps(sorted(map(str, meta(k, []) or [])), ensure_ascii=False)
             for k in ("held_deletes", "held_creates", "work_held_deletes")]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _run(rid, trigger, allow_deletes):
    c = {"created": 0, "updated": 0, "deleted": 0, "linked_new": 0, "conflicts": 0, "skipped": 0}
    counts = c                     # workers add their own counts into this one
    lines, blocked = [], []
    try:
        if not started():
            raise RuntimeError("Sync was never started for this database: nothing was changed. Press “Start "
                               "syncing” on the Sync page (it links the contacts both accounts already share).")
        if not enabled():
            raise RuntimeError("Sync is paused.")
        if writer.mode() == "off":
            raise RuntimeError("Write mode is off, so nothing can be synced.")
        check_accounts()
        test = writer.tests_only()          # write mode "test", or an API-key run (always test contacts only)
        data, folder_ids, names = _fetch()
        all_links = links()
        for side in SIDES:          # a side that suddenly reads (nearly) empty is an outage, not deletes
            have = sum(1 for lk in all_links if lk[COL[side][0]])
            if have >= 10 and len(data[side]) < have * 0.5:
                raise RuntimeError(f"{LABEL[side]} returned only {len(data[side])} contacts for {have} linked: "
                                   "stopped, nothing changed.")
        state["step"] = "Comparing"

        # 0) a link that lost one side (older versions could leave these) is no pair any more
        for lk in [x for x in all_links if not (x["ms_id"] and x["g_id"])]:
            store.x("DELETE FROM links WHERE id=?", (lk["id"],))
            lines.append(f"Removed a broken link for “{lk['name']}” (only one side was left)")
        all_links = [x for x in all_links if x["ms_id"] and x["g_id"]]

        # 1) links where a side is missing from the list
        gone = []
        for lk in all_links:
            missing = [s for s in SIDES if lk[COL[s][0]] not in data[s]]
            for s in missing:
                raw = really_gone(s, lk[COL[s][0]], folder_ids)
                if raw is not None:                         # still there: the list was just behind
                    data[s][lk[COL[s][0]]] = raw
            missing = [s for s in SIDES if lk[COL[s][0]] not in data[s]]
            if missing:
                gone.append((lk, missing))
        moved = _relink(gone, data, names, c, lines)        # still there under a new id: not a delete
        gone = [(lk, m) for lk, m in gone if lk["id"] not in moved]
        to_delete = [(lk, m[0]) for lk, m in gone if len(m) == 1]
        if one_way():               # deleted in Google: Microsoft 365 is never changed, the pair is just unlinked
            for lk, s in [x for x in to_delete if x[1] == "google"]:
                store.x("DELETE FROM links WHERE id=?", (lk["id"],))
                store.x("INSERT OR IGNORE INTO seen(side, id, ts) VALUES(?,?,?)", ("microsoft", lk["ms_id"], time.time()))
                # remembered so Cleanup doesn't offer (ticked) to copy it back to Google
                set_meta("oneway_unlinked", sorted(set(meta("oneway_unlinked", []) or []) | {lk["ms_id"]}))
                lines.append(f"Unlinked “{lk['name']}”: deleted in Google (Microsoft 365 is only read, it is not copied again)")
            to_delete = [x for x in to_delete if x[1] != "google"]
        max_del = int(store.load_settings().get("sync_max_deletes", 10))
        if len(to_delete) > max_del:
            # only the deletes the page showed by name are allowed by its button; new ones are held again
            ok = {tuple(x) for x in meta("held_deletes", [])} if allow_deletes else set()
            approved = [x for x in to_delete if (x[0]["ms_id"], x[0]["g_id"]) in ok]
            rest = [x for x in to_delete if (x[0]["ms_id"], x[0]["g_id"]) not in ok]
            if rest:                # anything not on the allowed list is held again, however few
                held = rest if allow_deletes else to_delete
                set_meta("held_deletes", [(lk["ms_id"], lk["g_id"]) for lk, _ in held])
                blocked.append(f"{len(held)} linked contacts were deleted on one side (more than {max_del}): "
                               + "; ".join(f"{_names([lk['name'] for lk, s in held if s == side])} deleted in "
                                           f"{LABEL[side]}" for side in SIDES if any(s == side for _, s in held))
                               + ". Their deletes were held back. Allow them if that's right.")
                to_delete = approved
            else:
                set_meta("held_deletes", None)
        else:
            set_meta("held_deletes", None)
        for lk, m in gone:
            if len(m) == 2:                     # gone from both: keep the last copies in the recycle bin
                if test and not is_test(lk["name"]):
                    continue                    # a test run leaves it, link and all, for the next full run
                if True:
                    writer.bin_only(lk["name"], [json.loads(lk["raw_ms"] or "{}")], [json.loads(lk["raw_g"] or "{}")],
                                    photos={s: backup.latest_photo(s, lk[COL[s][0]]) for s in SIDES},
                                    note="sync: deleted in both accounts")
                    lines.append(f"“{lk['name']}” was deleted in both accounts: the last copies are in the "
                                 "recycle bin")
                store.x("DELETE FROM links WHERE id=?", (lk["id"],))
        dropped = []                    # copies deleted in this run

        def one_delete(job):
            lk, gone_side = job
            c, lines = dict.fromkeys(counts, 0), []
            keep = OTHER[gone_side]
            if test and not is_test(lk["name"]):
                c["skipped"] += 1
                return c, lines
            try:
                saved = {gone_side: [json.loads(lk[COL[gone_side][2]] or "{}")]}
                photo = backup.latest_photo(gone_side, lk[COL[gone_side][0]])    # it's gone: use last night's
                if photo:
                    saved["photos"] = {gone_side: photo}
                writer.delete([{"side": keep, "id": lk[COL[keep][0]]}], also_saved=saved,
                              note=f"sync: deleted in {LABEL[gone_side]}")
                dropped.append((keep, lk[COL[keep][0]]))
                store.x("DELETE FROM links WHERE id=?", (lk["id"],))
                c["deleted"] += 1
                lines.append(f"Deleted “{lk['name']}” from {LABEL[keep]} (deleted in {LABEL[gone_side]})")
            except writer.Refused as e:
                c["skipped"] += 1
                lines.append(f"Skipped deleting “{lk['name']}”: {e}")
            except Exception as e:                  # one contact's trouble never stops the run
                log.exception("sync delete failed")
                c["skipped"] += 1
                lines.append(f"Failed deleting “{lk['name']}”: {e}"[:300])
            return c, lines

        def add_up(results):                       # each worker counted on its own: add them up
            for wc, wl in results:
                for k, v in wc.items():
                    counts[k] += v
                lines.extend(wl)

        add_up(par.run_all(one_delete, to_delete))
        for side, cid in dropped:       # gone now: a new contact must never be matched and linked to one of these
            data[side].pop(cid, None)

        # 2) links present on both sides (several at once: each link is its own pair of contacts)
        state["step"] = "Copying changes"

        def one_merge(lk):
            c, lines = dict.fromkeys(counts, 0), []
            a, b = data["microsoft"].get(lk["ms_id"]), data["google"].get(lk["g_id"])
            if a is None or b is None:
                return c, lines
            try:
                _merge(lk, a, b, test, c, lines)
            except Exception as e:
                log.exception("sync of one contact failed")
                c["skipped"] += 1
                lines.append(f"Failed syncing “{lk['name']}”: {e}"[:300])
            return c, lines

        add_up(par.run_all(one_merge, links()))

        # 3) contacts that appeared since the last run
        state["step"] = "Adding new contacts"
        _follow_moves(data)
        msg = _new_contacts(data, names, test, c, lines, folder_ids, allow_creates=allow_deletes)
        if msg:
            blocked.append(msg)
    except Exception as e:
        log.exception("sync run failed")
        store.x("UPDATE sync_runs SET error=? WHERE id=?", (str(e)[:500], rid))
    finally:
        store.x("UPDATE sync_runs SET finished=?, linked=?, created=?, updated=?, deleted=?, linked_new=?, "
                "conflicts=?, skipped=?, blocked=?, log=? WHERE id=?",
                (time.time(), store.q("SELECT COUNT(*) AS n FROM links")[0]["n"], c["created"], c["updated"],
                 c["deleted"], c["linked_new"], c["conflicts"], c["skipped"], " ".join(blocked) or None,
                 json.dumps(lines[:300]), rid))
        store.x("DELETE FROM sync_runs WHERE started < ?", (time.time() - 30 * 86400,))
    return rid


def _merge(lk, a, b, test, c, lines):
    ra, rb = rec_of("microsoft", a), rec_of("google", b)
    base_a, base_b = json.loads(lk["base_ms"] or "{}"), json.loads(lk["base_g"] or "{}")
    ca = {f for f in model.EDIT_FIELDS if ra.get(f) != base_a.get(f)}
    cb = {f for f in model.EDIT_FIELDS if rb.get(f) != base_b.get(f)}
    if not ca and not cb:
        if updated_of("microsoft", a) != lk["upd_ms"]:
            _save_link(lk["id"], "microsoft", a)        # something the sync doesn't copy changed: keep the copy current
        if updated_of("google", b) != lk["upd_g"]:
            _save_link(lk["id"], "google", b)
        return
    name = common("microsoft", a)["name"] or lk["name"]
    if test and not (is_test(name) and is_test(common("google", b)["name"])):
        c["skipped"] += 1
        return
    newer_ms = _when(updated_of("microsoft", a)) >= _when(updated_of("google", b))
    region = store.load_settings().get("default_region", "US")
    to_a, to_b = dict(ra), dict(rb)
    conflicts = []
    if one_way():
        # Microsoft 365 is the source: its changed fields go to Google; Google's own edits are kept there
        # (until that field changes in Microsoft 365) and never sent back
        for f in sorted(ca):
            to_b[f] = _copied(f, ra[f], base_a.get(f), rb[f], region)
        ca, cb = set(), set()
    for f in sorted(ca | cb):
        if f in ca and f not in cb:
            to_b[f] = _copied(f, ra[f], base_a.get(f), rb[f], region)
        elif f in cb and f not in ca:
            to_a[f] = _copied(f, rb[f], base_b.get(f), ra[f], region, to_side="microsoft")
        elif _norm(f, ra[f]) != _norm(f, rb[f]):
            win, lose = ("microsoft", "google") if newer_ms else ("google", "microsoft")
            val, lost = (ra[f], rb[f]) if newer_ms else (rb[f], ra[f])
            # a list: the newer one, and after it what only the other side holds (nothing of that is dropped)
            val = _copied(f, val, (base_a if newer_ms else base_b).get(f), lost, region)
            to_a[f], to_b[f] = val, val
            if f in ("emails", "phones") and not newer_ms:      # Outlook's own entries come last: keep them
                to_a[f] = _fit_outlook(f, val, _own(f, rb[f], base_b.get(f), ra[f], region))
            conflicts.append((f, win, lose, val, lost))
    written = set()
    read = {"microsoft": a, "google": b}
    try:
        for side, rec, cur, src in (("google", to_b, rb, "microsoft"), ("microsoft", to_a, ra, "google")):
            if rec == cur:
                continue
            # refused if the contact changed since this run read it: that edit is synced on the next run
            warns = writer.update([{"side": side, "id": lk[COL[side][0]]}], rec, action="sync",
                                  note=f"sync: changes from {LABEL[src]}",
                                  expect={side: updated_of(side, read[side])})
            written.add(side)
            c["updated"] += 1
            changed = sorted(f for f in model.EDIT_FIELDS if rec.get(f) != cur.get(f))
            lines.append(f"Updated “{name}” in {LABEL[side]}: {', '.join(changed)}"
                         + (f" ({'; '.join(warns)})" if warns else ""))
            for f, win, lose, val, lost in conflicts:
                if lose == side:            # this write settled it: now it goes in the conflict list (once)
                    store.x("INSERT INTO conflicts(ts, link_id, name, field, kept_side, kept_value, lost_side, "
                            "lost_value) VALUES(?,?,?,?,?,?,?,?)",
                            (time.time(), lk["id"], name, f, win, json.dumps(val), lose, json.dumps(lost)))
                    c["conflicts"] += 1
                    lines.append(f"Conflict on “{name}” ({f}): kept the newer {LABEL[win]} value")
    except Exception as e:
        # A write did not go through. The link must stay as it was before this run, so the next run sees
        # the change again and retries: saving new bases here would record the two sides as in step and
        # the edit would never be copied. (writer already reported a side that did go through, which moved
        # that side's base; changes that were copied are found equal next time and left alone.)
        _restore_bases(lk)
        if not isinstance(e, writer.Refused):
            raise
        c["skipped"] += 1
        lines.append(f"Skipped “{name}”: {e}")
        return
    # the new bases: a side this run wrote is read again; a side it did not write keeps the state it was
    # compared in (a later read could hold an edit made meanwhile, which would then never be copied)
    for side in SIDES:
        raw = writer._fresh({"side": side, "id": lk[COL[side][0]]})[0] if side in written else read[side]
        _save_link(lk["id"], side, raw)


def _new_contacts(data, names, test, c, lines, folder_ids=frozenset(), allow_creates=False):
    """Contacts that appeared since the last run: linked to the same person on the other side, or copied
    there. Returns a 'held back' message when more would be copied than sync_max_creates allows."""
    seen = {(r["side"], r["id"]) for r in store.q("SELECT side, id FROM seen")}
    linked = {("microsoft", lk["ms_id"]) for lk in links()} | {("google", lk["g_id"]) for lk in links()}
    region = store.load_settings().get("default_region", "US")
    unlinked = {s: [common(s, raw, names) for cid, raw in data[s].items() if (s, cid) not in linked] for s in SIDES}
    todo = [(side, cid, raw) for side in SIDES for cid, raw in data[side].items()
            if (side, cid) not in seen and (side, cid) not in linked and not (one_way() and side == "google")]
    # a second barrier next to started(): many new contacts at once is more likely a lost or replaced
    # database than real work, and copying them doubles people. Hold them until they are allowed by name.
    max_new = int(store.load_settings().get("sync_max_creates", 25))
    real = [x for x in todo if not (test and not is_test(common(x[0], x[2], names)["name"]))]
    left_out = len(real) < len(todo)            # a test run doesn't look at real contacts: it can't end a hold
    held_msg = None
    if len(real) > max_new:
        ok = {tuple(x) for x in meta("held_creates", [])} if allow_creates else set()
        if not {(s, cid) for s, cid, _ in real} <= ok:
            set_meta("held_creates", [(s, cid) for s, cid, _ in real])
            by_side = {s: [common(s, raw, names)["name"] or "(no name)" for x, _, raw in real if x == s] for s in SIDES}
            held_msg = (f"{len(real)} new contacts would be copied or linked in one run (more than {max_new}): "
                        + "; ".join(f"{_names(v)} new in {LABEL[s]}" for s, v in by_side.items() if v)
                        + ". Nothing new was copied. If the database was replaced or emptied, restore it or start "
                          "again instead; allow them only if they are really new.")
            todo = []
        elif not left_out:
            set_meta("held_creates", None)
    elif not left_out:
        set_meta("held_creates", None)
    for side, cid, raw in todo:
        other = OTHER[side]
        if (side, cid) in linked:
            continue
        new = common(side, raw, names)
        if test and not is_test(new["name"]):
            c["skipped"] += 1
            continue                        # not marked seen: it syncs once writing is "on"
        keys = clean.keys(new, region)
        try:
            match = there = None
            while True:
                match = next((o for o in unlinked[other] if (other, o["id"]) not in linked
                              and keys & clean.keys(o, region) and clean.names_match(new, o)), None)
                if not match:
                    break
                # read it directly first: the list can be behind, and a link to a copy that was just
                # deleted would get this new contact deleted on the next run
                there = really_gone(other, match["id"], folder_ids)
                if there is not None:
                    break
                data[other].pop(match["id"], None)
                unlinked[other] = [o for o in unlinked[other] if o["id"] != match["id"]]
            if match and not clean.same_person_name(new, match):
                # shares an email or phone with someone whose name differs (a company's main number, a
                # household line): neither linked nor copied, you decide on the Cleanup page
                c["skipped"] += 1
                lines.append(f"Left “{new['name']}” in {LABEL[side]} for the Cleanup page: it shares an email or "
                             f"phone with “{match['name']}” in {LABEL[other]}, but the names differ")
            elif match:
                pair = {side: raw, other: there}
                _new_link(pair["microsoft"], pair["google"])
                linked |= {("microsoft", _id("microsoft", pair["microsoft"])), ("google", _id("google", pair["google"]))}
                c["linked_new"] += 1
                lines.append(f"Linked new “{new['name']}” in {LABEL[side]} to the same contact in {LABEL[other]}")
            else:
                ids, warns = writer.create(model.editable(new), sides=(other,), action="sync",
                                           note=f"sync: new in {LABEL[side]}")
                # handled from this moment: if anything below fails, the next run must not copy it again
                store.x("INSERT OR IGNORE INTO seen(side, id, ts) VALUES(?,?,?)", (side, cid, time.time()))
                try:
                    made, _ = writer._fresh({"side": other, "id": ids[other]})
                except Exception:
                    made = writer.last_created.get(ids[other])     # the create's own answer: link it anyway
                    if not made:
                        raise
                pair = {side: raw, other: made}
                _new_link(pair["microsoft"], pair["google"])
                linked |= {(side, cid), (other, ids[other])}
                c["created"] += 1
                lines.append(f"Copied new “{new['name']}” from {LABEL[side]} to {LABEL[other]}"
                             + (f" ({'; '.join(warns)})" if warns else ""))
        except writer.Refused as e:
            c["skipped"] += 1
            lines.append(f"Skipped new “{new['name']}”: {e}")
            continue
        except Exception as e:
            log.exception("copying a new contact failed")
            c["skipped"] += 1
            lines.append(f"Failed copying new “{new['name']}”: {e}"[:300])
            continue
        store.x("INSERT OR IGNORE INTO seen(side, id, ts) VALUES(?,?,?)", (side, cid, time.time()))
    return held_msg


# ---------- keeping links right after changes made from the pages ----------

_outside = threading.local()      # see outside_change()


class outside_change:
    """Writes made inside this block count as changes made in that account, not as the sync's own: the
    two-way sync then carries them on as usual. The work-account copy writes to Google this way, so a
    work contact it creates there is copied to Microsoft 365 by the next two-way run (0.16.0 marked it
    seen, and it never got there)."""
    def __enter__(self):
        _outside.on = getattr(_outside, "on", 0) + 1

    def __exit__(self, *a):
        _outside.on -= 1


def after_write(removed=(), upserted=()):
    """Called after every write (pages, restores, sync itself). An edited contact's base becomes
    what was just written, so the next run doesn't copy it again; deleted contacts lose their
    link; a contact restored to both sides at once is linked."""
    if getattr(_outside, "on", 0):
        return                      # an outside change (work-account copy): the next run syncs it
    if not store.q("SELECT 1 FROM sqlite_master WHERE name='links'"):
        return
    for side, cid in removed:                        # a deleted copy ends its link (no half links)
        store.x(f"DELETE FROM links WHERE {COL[side][0]}=?", (cid,))
    for side, raw in upserted:
        rows = store.q(f"SELECT * FROM links WHERE {COL[side][0]}=?", (_id(side, raw),))
        before = writer.before_write(side, _id(side, raw))
        for r in rows:
            _save_link(r["id"], side, raw)
            if before is not None and r[COL[side][1]]:
                # only the fields this write changed count as in step: an edit made in this account since
                # the last run, in another field, must still be copied by the next run (0.17.0 lost it when
                # a Cleanup row changed the same contact)
                old_base, was, now = json.loads(r[COL[side][1]]), rec_of(side, before), rec_of(side, raw)
                base = {f: (now.get(f) if now.get(f) != was.get(f) else old_base.get(f)) for f in model.EDIT_FIELDS}
                store.x(f"UPDATE links SET {COL[side][1]}=? WHERE id=?", (json.dumps(base), r["id"]))
        store.x("INSERT OR IGNORE INTO seen(side, id, ts) VALUES(?,?,?)", (side, _id(side, raw), time.time()))
    by_side = {s: [raw for x, raw in upserted if x == s] for s in SIDES}
    if len(by_side["microsoft"]) == 1 and len(by_side["google"]) == 1:
        ms, g = by_side["microsoft"][0], by_side["google"][0]
        if not store.q("SELECT 1 FROM links WHERE ms_id=? OR g_id=?", (ms["id"], g["resourceName"])):
            _new_link(ms, g)


# ---------- for the pages ----------

def status():
    last = (store.q("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1") or [None])[0]
    s = store.load_settings()
    return {"enabled": bool(s.get("sync_enabled")), "minutes": int(s.get("sync_minutes", 60)),
            "max_deletes": int(s.get("sync_max_deletes", 10)), "max_creates": int(s.get("sync_max_creates", 25)),
            "running": state["running"], "step": state["step"],
            "linked": store.q("SELECT COUNT(*) AS n FROM links")[0]["n"], "started": started(), "last": last}


def on_hold():
    """What the sync is holding back until it is allowed on the Sync page (for the Dashboard), or None:
    {"creates": n, "deletes": n, "work_deletes": n, "since": start of the first run in a row that held}."""
    n = lambda key: len(meta(key, []) or [])
    held = {"creates": n("held_creates"), "deletes": n("held_deletes"), "work_deletes": n("work_held_deletes")}
    if not any(held.values()):
        return None
    since = None
    for r in store.q("SELECT started, blocked FROM sync_runs ORDER BY id DESC LIMIT 2000"):
        if not r["blocked"]:
            break
        since = r["started"]
    return dict(held, since=since)


def recent_runs(n=20):
    return store.q("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (n,))


def recent_conflicts(n=50):
    return store.q("SELECT * FROM conflicts ORDER BY id DESC LIMIT ?", (n,))


def pause(on):
    s = store.load_settings()
    s["sync_enabled"] = bool(on)
    store.save_settings(s)
