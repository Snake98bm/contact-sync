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


def enabled():
    return WORK.status()["state"] == "ok"


def links():
    return store.q("SELECT * FROM work_links")


def recent_runs(n=10):
    return store.q("SELECT * FROM work_runs ORDER BY id DESC LIMIT ?", (n,))


def _gone(cid, folder_ids):
    """True if the work contact really is gone (not found, or moved to Deleted Items)."""
    try:
        raw = WORK.get_contact(cid)
        return raw.get("parentFolderId") not in folder_ids
    except net.HttpError as e:
        if e.status in (404, 410):
            return True
        raise


def _first_link(rec_w, rec_g, region):
    """Joining a work contact to a person already in Google: add its list entries, fill empty fields."""
    out = dict(rec_g)
    for f in model.EDIT_FIELDS:
        if f in sync.LIST_FIELDS:
            out[f] = sync._copied(f, rec_w.get(f) or [], [], rec_g.get(f) or [], region)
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


def run(test=None):
    """One pass. Returns the run row id, or None when the work account isn't signed in or a run is
    already going (0.16.0 started one every 20 s in parallel, and each copied the new contacts again)."""
    if not enabled():
        return None
    if not _lock.acquire(blocking=False):
        log.info("work account copy skipped: one is already running")
        return None
    try:
        return _run(test)
    finally:
        _lock.release()


def _run(test):
    test = writer.tests_only() if test is None else test
    rid = store.x("INSERT INTO work_runs(started) VALUES(?)", (time.time(),))
    c = dict.fromkeys(("created", "updated", "linked_new", "unlinked", "deleted", "skipped"), 0)
    lines = []
    region = store.load_settings().get("default_region", "US")
    try:
        if writer.mode() == "off":
            raise RuntimeError("Write mode is off, so nothing can be copied.")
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
        deletes = 0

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
                    store.x("INSERT OR IGNORE INTO work_dropped(work_id, ts) VALUES(?,?)", (lk["work_id"], time.time()))
                    c["unlinked"] += 1
                    lines.append(f"Unlinked “{name}”: deleted in Google, not copied again")
                    continue
                if w is None:                                  # gone from the work account
                    if test and not sync.is_test(name):
                        c["skipped"] += 1
                        continue
                    if lk["created"]:
                        if deletes >= max_del:
                            c["skipped"] += 1
                            lines.append(f"Held back deleting “{name}”: more than {max_del} deletes in one run")
                            continue
                        writer.delete([{"side": "google", "id": lk["g_id"]}], note="work account: deleted there")
                        deletes += 1
                        c["deleted"] += 1
                        lines.append(f"Deleted “{name}” from Google (deleted in the work account)")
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
        linked_w = {lk["work_id"] for lk in links()}
        linked_g = {lk["g_id"] for lk in links()}
        dropped = {r["work_id"] for r in store.q("SELECT work_id FROM work_dropped")}
        gcommon = [sync.common("google", p, names) for p in people]
        for wid, w in work.items():
            if wid in linked_w or wid in dropped:
                continue
            new_c = sync.common("microsoft", w)
            name = new_c["name"] or "(no name)"
            if test and not sync.is_test(name):
                c["skipped"] += 1
                continue
            try:
                rec_w = model.editable(new_c)
                keys = clean.keys(new_c, region)
                match = next((o for o in gcommon if o["id"] not in linked_g and keys & clean.keys(o, region)
                              and clean.names_match(new_c, o)), None)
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
                "deleted=?, skipped=?, log=? WHERE id=?",
                (time.time(), store.q("SELECT COUNT(*) AS n FROM work_links")[0]["n"], c["created"], c["updated"],
                 c["linked_new"], c["unlinked"], c["deleted"], c["skipped"], json.dumps(lines[:300]), rid))
        store.x("DELETE FROM work_runs WHERE started < ?", (time.time() - 30 * 86400,))
    return rid
