"""One-way copy of a second Microsoft 365 account (the "work account") into Google.

The work account is only ever read (msgraph.WORK: Contacts.Read, and nothing here calls a write on it).
Each run, before the normal two-way sync:
- a work contact that is new is linked to the same person in Google (same email or phone, matching name),
  or created in Google. Linking to a person you already have adds the work emails, phones and addresses
  and fills only fields that are empty in Google: your own data is never overwritten by that first link;
- a linked work contact that changed: the changed fields are copied to its Google copy (lists keep
  Google's own entries, as in the two-way sync);
- a work contact that is gone (deleted, or in Deleted Items): its Google copy is deleted (recycle bin)
  only if this copy made it; a person you already had is just unlinked;
- a Google copy that you deleted: unlinked and never copied again.
Edits made in Google stay there until that field changes in the work account.
The two-way sync then carries the Google contacts on to the main Microsoft 365 account as usual.
Every write goes through writer.py (write mode, copies, recycle bin) and only ever to Google.
"""
import json
import logging
import threading
import time

import clean
import google
import model
import msgraph
import net
import store
import sync
import writer

log = logging.getLogger("worksync")
WORK = msgraph.WORK
_lock = threading.Lock()      # one run at a time: a second run in parallel copies every new contact again

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_links(
  work_id TEXT PRIMARY KEY, g_id TEXT UNIQUE, name TEXT, base TEXT, upd TEXT, created INTEGER, synced REAL);
CREATE TABLE IF NOT EXISTS work_dropped(work_id TEXT PRIMARY KEY, ts REAL);
CREATE TABLE IF NOT EXISTS work_runs(
  id INTEGER PRIMARY KEY, started REAL, finished REAL, linked INTEGER,
  created INTEGER DEFAULT 0, updated INTEGER DEFAULT 0, linked_new INTEGER DEFAULT 0,
  unlinked INTEGER DEFAULT 0, deleted INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, error TEXT, log TEXT);
"""


def init():
    with store.connect() as db:
        db.executescript(SCHEMA)
        for table, col in (("work_dropped", "fp"), ("work_dropped", "name"), ("work_runs", "blocked")):
            if col not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")


def dropped():
    """Work contacts that are never copied again because their Google copy was deleted: [{work_id, name, ts}]."""
    return store.q("SELECT work_id, name, ts FROM work_dropped ORDER BY ts DESC")


def undrop(work_id):
    """'Copy again': the next run copies (or links) this work contact once more."""
    store.x("DELETE FROM work_dropped WHERE work_id=?", (work_id,))


def held_text():
    """The newest run's held-back message, for the Sync page (None when nothing is held)."""
    r = (recent_runs(1) or [None])[0]
    return (r or {}).get("blocked")


def enabled():
    return WORK.status()["state"] == "ok"


def links():
    return store.q("SELECT * FROM work_links")


def recent_runs(n=10):
    return store.q("SELECT * FROM work_runs ORDER BY id DESC LIMIT ?", (n,))


def copied_ids():
    """The contacts this copy made: {(side, id)}. The Google copies it created, and their Microsoft 365
    copies made by the two-way sync. They mirror the work account, which is read only, so the cleanup
    leaves them alone (Brad, Dec 8 2026). A person you already had, that a work contact was linked to,
    is yours and is not in this set."""
    if not store.q("SELECT 1 FROM sqlite_master WHERE name='work_links'"):
        return set()
    g_ids = {r["g_id"] for r in store.q("SELECT g_id FROM work_links WHERE created=1")}
    out = {("google", g) for g in g_ids}
    if store.q("SELECT 1 FROM sqlite_master WHERE name='links'"):
        out |= {("microsoft", r["ms_id"]) for r in store.q("SELECT ms_id, g_id FROM links")
                if r["g_id"] in g_ids and r["ms_id"]}
    return out


PUBLIC_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
               "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com"}


def work_domain():
    """The work account's email domain (buenobev.com), or "" when unknown or a public mail service."""
    acct = (WORK.status().get("account") or "") if WORK.configured() else ""
    dom = acct.rsplit("@", 1)[-1].strip().lower() if "@" in acct else ""
    return "" if dom in PUBLIC_MAIL else dom


def read_only_ids(contacts=()):
    """Everything the cleanup must leave alone because it comes from the read-only work account (Brad, Dec 8
    and Dec 14 2026): the Google copies this copy made, every Google contact linked to a work contact (also one
    that was linked rather than created), any contact with an email at the work domain, and the Microsoft 365
    copies of all of those."""
    out = copied_ids()
    g_ids = set()
    if store.q("SELECT 1 FROM sqlite_master WHERE name='work_links'"):
        g_ids = {r["g_id"] for r in store.q("SELECT g_id FROM work_links") if r["g_id"]}
    out |= {("google", g) for g in g_ids}
    dom = work_domain()
    if dom:
        out |= {(c["side"], c["id"]) for c in contacts
                if any(str(e).strip().lower().endswith("@" + dom) for e in c.get("emails") or [])}
    if store.q("SELECT 1 FROM sqlite_master WHERE name='links'"):
        for r in store.q("SELECT ms_id, g_id FROM links"):
            if ("google", r["g_id"]) in out and r["ms_id"]:
                out.add(("microsoft", r["ms_id"]))
            if ("microsoft", r["ms_id"]) in out and r["g_id"]:
                out.add(("google", r["g_id"]))
    return out


def _gone(cid, folder_ids):
    """True if the work contact really is gone (not found, or moved to Deleted Items)."""
    try:
        raw = WORK.get_contact(cid)
        return raw.get("parentFolderId") not in folder_ids
    except net.HttpError as e:
        if e.status in (404, 410):
            return True
        raise


def _union(field, mine, theirs, region):
    """Google's own entries first, then the work entries it doesn't have: nothing of yours is dropped."""
    had = {sync._item_key(field, x, region) for x in mine}
    return list(mine) + [x for x in theirs if sync._item_key(field, x, region) not in had]


def _first_link(rec_w, rec_g, region):
    """Joining a work contact to a person already in Google: add its list entries, fill empty fields.
    Your own entries stay and stay first (0.16.0 could drop your address of the same kind)."""
    out = dict(rec_g)
    for f in model.EDIT_FIELDS:
        if f in sync.LIST_FIELDS:
            out[f] = _union(f, rec_g.get(f) or [], rec_w.get(f) or [], region)
        elif not rec_g.get(f) and rec_w.get(f):
            out[f] = rec_w[f]
    return out


def _save(work_id, g_id, name, rec_w, raw_w, created=None):
    store.x("INSERT INTO work_links(work_id, g_id, name, base, upd, created, synced) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(work_id) DO UPDATE SET g_id=excluded.g_id, name=excluded.name, base=excluded.base, "
            "upd=excluded.upd, synced=excluded.synced",
            (work_id, g_id, name, json.dumps(rec_w), raw_w.get("lastModifiedDateTime", ""),
             1 if created else 0, time.time()))


def running():
    return _lock.locked()


def run(test=None, allow_deletes=False):
    """One pass. Returns the run row id, or None when there is nothing to do: the work account isn't
    signed in, the sync is paused, the cleanup is running, or a run is already going (0.16.0 started one
    every 20 s in parallel, and each copied the new contacts again)."""
    if not enabled():
        return None
    if not sync.enabled():
        log.info("work account copy skipped: the sync is paused")
        return None
    if not sync.started():
        log.info("work account copy skipped: the sync was never started for this database")
        return None
    if writer.busy.get("cleanup"):
        log.info("work account copy skipped: the cleanup is running")
        return None
    if not _lock.acquire(blocking=False):
        log.info("work account copy skipped: one is already running")
        return None
    writer.busy["sync"] = True          # the cleanup waits for this, as for the two-way sync
    try:
        with sync.outside_change():     # our Google writes are changes the two-way sync must carry on
            return _run(test, allow_deletes)
    finally:
        writer.busy["sync"] = False
        _lock.release()


def _same_person(c, cands, region):
    """The same person among cands: a shared email or phone AND the same first and last name. A colleague who
    only shares the company's main number and a first name is someone else (0.17.0 linked them as one)."""
    keys = clean.keys(c, region)
    return next((o for o in cands if keys & clean.keys(o, region) and clean.same_person_name(c, o)), None)


def _run(test, allow_deletes):
    test = writer.tests_only() if test is None else test
    rid = store.x("INSERT INTO work_runs(started) VALUES(?)", (time.time(),))
    c = dict.fromkeys(("created", "updated", "linked_new", "unlinked", "deleted", "skipped"), 0)
    lines = []
    region = store.load_settings().get("default_region", "US")
    try:
        if writer.mode() == "off":
            raise RuntimeError("Write mode is off, so nothing can be copied.")
        t = store.load_tokens()
        w, m = t.get(WORK.key) or {}, t.get(msgraph.MAIN.key) or {}
        wid = {"id": w.get("user_id"), "email": (w.get("account") or "").lower() or None}
        mid = {"id": m.get("user_id"), "email": (m.get("account") or "").lower() or None}
        if (wid["id"] and wid["id"] == mid["id"]) or (wid["email"] and wid["email"] == mid["email"]):
            raise RuntimeError("The work account card is signed in with the main Microsoft 365 account. Nothing was "
                               "changed. Sign in to the work account there.")
        kept = sync.meta("work_account", {}) or {}
        if not sync.same_account(kept, wid):
            raise RuntimeError(f"The work account signed in now ({wid['email'] or 'unknown'}) is not the one its "
                               f"contacts were copied from ({kept.get('email') or 'unknown'}). Nothing was changed.")
        sync.set_meta("work_account", {k: kept.get(k) or wid.get(k) for k in ("id", "email")})
        items, folders = WORK.fetch_all()
        work = {w["id"]: w for w in items}
        folder_ids = {f["id"] for f in folders} | {w.get("parentFolderId") for w in items if w.get("parentFolderId")}
        people, groups = google.fetch_all()
        names = {g["resourceName"]: g.get("name", "") for g in groups}
        gdata = {p["resourceName"]: p for p in people}
        all_links = links()
        if len(all_links) >= 10 and len(work) < len(all_links) * 0.5:
            raise RuntimeError(f"The work account returned only {len(work)} contacts for {len(all_links)} linked: "
                               "stopped, nothing changed.")
        max_del = int(store.load_settings().get("sync_max_deletes", 10))
        linked_w = {lk["work_id"] for lk in all_links}
        # a never-copy-again work contact that moved to another folder (new id): it stays never-copy-again
        drows = store.q("SELECT work_id, fp FROM work_dropped")
        fp_now = {wid: sync._fp(w) for wid, w in work.items()}
        by_fp = {}
        for wid, fp in fp_now.items():
            by_fp.setdefault(fp, []).append(wid)
        known = {r["work_id"] for r in drows} | {lk["work_id"] for lk in all_links}
        for r in drows:
            if r["work_id"] in work:
                store.x("UPDATE work_dropped SET fp=? WHERE work_id=?", (fp_now[r["work_id"]], r["work_id"]))
            elif r["fp"]:
                new = next((w for w in by_fp.get(r["fp"], []) if w not in known), None)
                if new:
                    store.x("UPDATE work_dropped SET work_id=? WHERE work_id=?", (new, r["work_id"]))
                    known.add(new)
        dropped = {r["work_id"] for r in store.q("SELECT work_id FROM work_dropped")}
        # work contacts not linked yet, as they look: a linked one that vanished may be here under a new id
        # (Outlook gives a contact a new id when it is moved to another folder)
        unlinked = {wid: sync.common("microsoft", w) for wid, w in work.items() if wid not in linked_w and wid not in dropped}

        # the deletes this run would do: more than the limit means something is off (a folder removed, another
        # sign-in): then none is done until you allow them, as in the two-way sync
        gone = {lk["work_id"] for lk in all_links if lk["created"] and lk["work_id"] not in work}
        # the page's button allows only the deletes it showed by name (0.17.0: it lifted the limit for all)
        ok = set(sync.meta("work_held_deletes", [])) if allow_deletes else set()
        hold_deletes = len(gone) > max_del and not gone <= ok
        blocked = None
        if hold_deletes:
            sync.set_meta("work_held_deletes", sorted(gone))
            blocked = (f"The work account copy held back {len(gone)} deletes in Google (more than {max_del} in one "
                       f"run): {sync._names([lk['name'] for lk in all_links if lk['work_id'] in gone])}, gone from "
                       "the work account. Nothing was deleted. Allow them if that's right.")
            lines.append(blocked)
        else:
            sync.set_meta("work_held_deletes", None)

        # 1) linked contacts
        for lk in all_links:
            name = lk["name"]
            try:
                w = work.get(lk["work_id"])
                if w is None and not _gone(lk["work_id"], folder_ids):
                    continue                                   # the list was behind: next run
                g = gdata.get(lk["g_id"]) or sync.really_gone("google", lk["g_id"], frozenset())
                if g is None:                                  # you deleted the Google copy: leave it deleted
                    store.x("DELETE FROM work_links WHERE work_id=?", (lk["work_id"],))
                    store.x("INSERT OR IGNORE INTO work_dropped(work_id, ts, name, fp) VALUES(?,?,?,?)",
                            (lk["work_id"], time.time(), name, sync._fp(w) if w else None))
                    c["unlinked"] += 1
                    lines.append(f"Unlinked “{name}”: deleted in Google, not copied again")
                    continue
                if w is None:                                  # gone from the work account, or moved?
                    old = json.loads(lk["base"] or "{}")
                    cands = [dict(v, id=k) for k, v in unlinked.items()]
                    # exactly what it was (also one without email or phone), else the same person by email/phone
                    moved = next((x for x in cands if model.editable(x) == old), None) if old else None
                    moved = moved or (_same_person(dict(old, name=model.display_name(old) or name), cands, region)
                                      if old else None)
                    if moved:                                  # same person under a new id: keep the link
                        w = work[moved["id"]]
                        store.x("DELETE FROM work_links WHERE work_id=?", (lk["work_id"],))
                        _save(moved["id"], lk["g_id"], name, old, w, created=lk["created"])
                        unlinked.pop(moved["id"])
                        lk = dict(lk, work_id=moved["id"])
                        lines.append(f"“{name}” moved to another folder in the work account: link kept")
                    elif test and not sync.is_test(name):
                        c["skipped"] += 1
                        continue
                    elif lk["created"]:
                        if hold_deletes:
                            c["skipped"] += 1
                            continue
                        writer.delete([{"side": "google", "id": lk["g_id"]}], note="work account: deleted there")
                        c["deleted"] += 1
                        lines.append(f"Deleted “{name}” from Google (deleted in the work account)")
                        store.x("DELETE FROM work_links WHERE work_id=?", (lk["work_id"],))
                        continue
                    else:
                        c["unlinked"] += 1
                        lines.append(f"Unlinked “{name}”: gone from the work account, kept in Google (you had it before)")
                        store.x("DELETE FROM work_links WHERE work_id=?", (lk["work_id"],))
                        continue
                rec_w, rec_g = sync.rec_of("microsoft", w), sync.rec_of("google", g)
                base = json.loads(lk["base"] or "{}")
                changed = [f for f in model.EDIT_FIELDS if rec_w.get(f) != base.get(f)]
                if not changed:
                    continue
                if test and not sync.is_test(model.display_name(rec_w) or name):
                    c["skipped"] += 1
                    continue
                new = dict(rec_g)
                for f in changed:
                    new[f] = sync._copied(f, rec_w.get(f), base.get(f), rec_g.get(f), region)
                if new != rec_g:
                    writer.update([{"side": "google", "id": lk["g_id"]}], new, action="sync",
                                  note="work account: changes copied")
                    c["updated"] += 1
                    lines.append(f"Updated “{name}” in Google from the work account: {', '.join(changed)}")
                _save(lk["work_id"], lk["g_id"], model.display_name(rec_w) or name, rec_w, w)
            except writer.Refused as e:
                c["skipped"] += 1
                lines.append(f"Skipped “{name}”: {e}")
            except Exception as e:                             # one contact's trouble never stops the run
                log.exception("work sync of one contact failed")
                c["skipped"] += 1
                lines.append(f"Failed “{name}”: {e}"[:300])

        # 2) new work contacts
        linked_g = {lk["g_id"] for lk in links()}
        gcommon = [sync.common("google", p, names) for p in people]
        for wid, new_c in unlinked.items():
            w = work[wid]
            name = new_c["name"] or "(no name)"
            if test and not sync.is_test(name):
                c["skipped"] += 1
                continue
            try:
                rec_w = model.editable(new_c)
                match = _same_person(new_c, gcommon, region)
                while match and match["id"] not in linked_g and match["id"] in gdata \
                        and sync.really_gone("google", match["id"], frozenset()) is None:
                    gcommon = [o for o in gcommon if o["id"] != match["id"]]      # trashed: never link to it
                    match = _same_person(new_c, gcommon, region)
                if match and match["id"] in linked_g:          # the same person twice in the work account
                    c["skipped"] += 1
                    lines.append(f"Skipped “{name}”: already in Google from another work contact of the same person")
                    continue
                if match:
                    rec_g = sync.rec_of("google", gdata[match["id"]])
                    merged = _first_link(rec_w, rec_g, region)
                    if merged != rec_g:
                        writer.update([{"side": "google", "id": match["id"]}], merged, action="sync",
                                      note="work account: linked, work details added")
                    _save(wid, match["id"], name, rec_w, w, created=False)
                    linked_g.add(match["id"])
                    c["linked_new"] += 1
                    lines.append(f"Linked “{name}” from the work account to the same contact in Google")
                else:
                    ids, warns = writer.create(rec_w, sides=("google",), action="sync",
                                               note="work account: new contact")
                    _save(wid, ids["google"], name, rec_w, w, created=True)
                    linked_g.add(ids["google"])
                    gcommon.append(dict(new_c, id=ids["google"]))   # a second work copy of this person links here
                    c["created"] += 1
                    lines.append(f"Copied “{name}” from the work account to Google"
                                 + (f" ({'; '.join(warns)})" if warns else ""))
            except writer.Refused as e:
                c["skipped"] += 1
                lines.append(f"Skipped new “{name}”: {e}")
            except Exception as e:
                log.exception("copying a work contact failed")
                c["skipped"] += 1
                lines.append(f"Failed copying “{name}”: {e}"[:300])
    except Exception as e:
        log.exception("work sync run failed")
        store.x("UPDATE work_runs SET error=? WHERE id=?", (str(e)[:500], rid))
    finally:
        store.x("UPDATE work_runs SET finished=?, linked=?, created=?, updated=?, linked_new=?, unlinked=?, "
                "deleted=?, skipped=?, log=?, blocked=? WHERE id=?",
                (time.time(), store.q("SELECT COUNT(*) AS n FROM work_links")[0]["n"], c["created"], c["updated"],
                 c["linked_new"], c["unlinked"], c["deleted"], c["skipped"], json.dumps(lines[:300]),
                 locals().get("blocked"), rid))
        store.x("DELETE FROM work_runs WHERE started < ?", (time.time() - 30 * 86400,))
    return rid
