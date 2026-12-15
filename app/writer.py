"""Every change to a contact goes through here.

- Write mode (Settings): "off" = nothing can be written; "test" = only contacts whose name starts
  with "Contact-Sync Test"; "on" = any contact.
- Before an edit or delete, a fresh copy of each side is read and saved: edits to the contact's
  history (any version can be put back), deletes to the recycle bin (kept 2 years, restorable to
  both accounts). Restores write the saved copy back as it was, field for field.
- Edits are merged into the current data, so fields the edit page doesn't show are kept.
- A change that fails half-way (one side done, the other not) is recorded, and a retry of a
  restore only finishes the missing side.
- Outlook also keeps deleted contacts in Deleted Items, and Google in Trash for 30 days.
"""
import base64
import contextlib
import contextvars
import json
import logging
import threading
import time
import uuid

import google
import model
import msgraph
import net
import store

log = logging.getLogger("writer")
TEST_PREFIX = "Contact-Sync Test"
BIN_DAYS = 730                  # 2 years
MODES = ("off", "test", "on")
SIDE_NAME = {"microsoft": "Microsoft 365", "google": "Google"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions(
  id INTEGER PRIMARY KEY, ts REAL, side TEXT, cid TEXT, name TEXT, action TEXT,
  before TEXT, after TEXT, note TEXT, batch TEXT);
CREATE INDEX IF NOT EXISTS versions_cid ON versions(cid);
CREATE TABLE IF NOT EXISTS bin(
  id INTEGER PRIMARY KEY, ts REAL, name TEXT, ms_raw TEXT, g_raw TEXT, restored REAL, note TEXT);
"""

_lock = threading.Lock()          # whole-account jobs (restore from the bin, label delete)
_locks, _locks_guard = {}, threading.Lock()
# "test contacts only" for the code inside `with test_only():`. A context variable, not a thread-local:
# par.run_all hands the caller's context to its workers, so the limit also holds in their threads.
_test_only = contextvars.ContextVar("contact_sync_test_only", default=False)


@contextlib.contextmanager
def _hold(members):
    """Lock just these contacts, so changes to different people can run at the same time
    (sync and cleanup use several workers) while two changes to one person never overlap."""
    keys = sorted({(m["side"], m["id"]) for m in members if m.get("id")})
    with _locks_guard:
        ls = [_locks.setdefault(k, threading.Lock()) for k in keys]
    for lk in ls:
        lk.acquire()
    try:
        yield
    finally:
        for lk in reversed(ls):
            lk.release()
# Long jobs that must not overlap: the cleanup sets busy["cleanup"], the sync sets busy["sync"].
# Each checks the other before it starts.
busy = {"cleanup": False, "sync": False}
listener = None          # set by main: called as listener(removed=[(side, id)], upserted=[(side, raw)])


class Refused(Exception):
    pass


def init():
    with store.connect() as db:
        db.executescript(SCHEMA)
        cols = {r[1] for r in db.execute("PRAGMA table_info(versions)")}
        if "batch" not in cols:                      # tables made by 0.5.0
            db.execute("ALTER TABLE versions ADD COLUMN batch TEXT")
        bcols = {r[1] for r in db.execute("PRAGMA table_info(bin)")}
        for col in ("ms_photo", "g_photo"):          # base64 photos, added in 0.9.0
            if col not in bcols:
                db.execute(f"ALTER TABLE bin ADD COLUMN {col} TEXT")


def mode():
    m = store.load_settings().get("write_mode", "test")
    return m if m in MODES else "off"


class test_only:
    """`with writer.test_only():` limits writes to test contacts whatever the mode (API-key calls).
    It also holds in the worker threads that par.run_all starts from inside the block."""
    def __enter__(self):
        self._token = _test_only.set(True)

    def __exit__(self, *exc):
        _test_only.reset(self._token)


def tests_only():
    """True when only "Contact-Sync Test..." contacts may be written: write mode "test", or inside test_only()."""
    return mode() == "test" or _test_only.get()


def _check(*names):
    m = mode()
    if m == "off":
        raise Refused("Writing is off (Settings → Write mode).")
    if m == "test" or _test_only.get():
        bad = [n for n in names if not (n or "").startswith(TEST_PREFIX)]
        if bad:
            raise Refused(f"Write mode is “test”: only contacts named “{TEST_PREFIX}…” can be changed "
                          f"(not “{bad[0]}”). Switch to “on” in Settings.")


def _writable(*sides):
    ro = [s for s in sides if s in net.READ_ONLY_SIDES]
    if ro:
        raise Refused(f"{SIDE_NAME[ro[0]]} is only read here (one-way sync): nothing is changed there.")


_before = threading.local()       # during a write's notice: {(side, id): raw before the write}
last_created = {}                 # id -> the create's own answer, for when the read after it fails


def before_write(side, cid):
    """The raw copy a contact had just before the write being reported to the listener (or None)."""
    return (getattr(_before, "map", None) or {}).get((side, cid))


def _notify(removed=(), upserted=()):
    if listener:
        try:
            listener(removed=list(removed), upserted=list(upserted))
        except Exception:
            log.exception("updating the page data after a change failed")


def _version(side, cid, name, action, before=None, after=None, note="", batch=None):
    return store.x("INSERT INTO versions(ts, side, cid, name, action, before, after, note, batch) "
                   "VALUES(?,?,?,?,?,?,?,?,?)",
                   (time.time(), side, cid, name, action, json.dumps(before) if before is not None else None,
                    json.dumps(after) if after is not None else None, note, batch))


def _fresh(member):
    """Current raw copy and common shape of one side's contact."""
    if member["side"] == "microsoft":
        raw = msgraph.get_contact(member["id"])
        return raw, model.from_graph(raw)
    raw = google.get_person(member["id"])
    return raw, model.from_people(raw, {})


def _id_of(side, raw):
    return raw.get("id") if side == "microsoft" else raw.get("resourceName")


def _send(side, cid, rec=None, base=None, raw=None):
    """One write. rec: edit merged onto base (the current raw). raw: a saved copy written back as
    it was. cid None = create. Returns (raw after, warnings)."""
    warn = []
    _writable(side)
    with net.writes_allowed():
        if side == "microsoft":
            if raw is not None:
                body = model.graph_writable(raw)
            else:
                body, warn = model.to_graph(rec, base)
            out = msgraph.update_contact(cid, body) if cid else msgraph.create_contact(body)
        else:
            if raw is not None:
                body, fields = model.people_writable(raw), model.GOOGLE_ALL_FIELDS
            else:
                body, fields = model.to_people(rec, base), model.GOOGLE_FIELDS
            if cid:
                body["etag"] = (base or {}).get("etag") or google.get_person(cid)["etag"]
                out = google.update_person(cid, body, fields)
            else:
                try:
                    out = google.create_person(body)
                except net.HttpError as e:
                    if raw is not None and body.get("memberships") and e.status in (400, 404):   # a label it was in is gone (Google says 404 or 400)
                        # a label it belonged to no longer exists: restore without labels
                        body["memberships"] = []
                        out = google.create_person(body)
                        warn.append("a Google label it was in no longer exists, so it was restored without labels")
                    else:
                        raise
                # a contact outside "My Contacts" lives only in its labels and vanishes if a label goes
                groups = [(m.get("contactGroupMembership") or {}).get("contactGroupResourceName")
                          for m in out.get("memberships") or []]
                if "contactGroups/myContacts" not in groups and out.get("resourceName"):
                    google.add_to_my_contacts([out["resourceName"]])
    return out, warn


def get_photo(side, cid, raw=None):
    """A contact's photo as bytes, or None (no photo, or it couldn't be read: a photo never blocks a delete)."""
    try:
        if side == "microsoft":
            return msgraph.get_photo(cid)
        return google.get_photo(raw if raw is not None else google.get_person(cid))
    except Exception as e:
        log.warning("couldn't read the photo of %s on %s: %s", cid[-12:], side, e)
        return None


def _image_type(data):
    return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/gif" if data[:3] == b"GIF" else "image/jpeg"


def put_photo(side, cid, data):
    """Upload a photo (inside the write guard). Errors are returned as a warning text, not raised."""
    if side in net.READ_ONLY_SIDES:
        return ""
    try:
        with net.writes_allowed():
            if side == "microsoft":
                msgraph.put_photo(cid, data, _image_type(data))
            else:
                google.put_photo(cid, data)
        return ""
    except Exception as e:
        log.warning("photo upload to %s failed: %s", side, e)
        return f"the photo couldn't be put back ({e})"[:200]


def _one_per_side(members):
    sides = [m["side"] for m in members]
    if len(sides) != len(set(sides)):
        raise Refused("This person has duplicate copies on one side. Merge them first (cleanup).")


def _partial(done, side, e):
    ok = ", ".join(SIDE_NAME[s] for s in done) or "nothing"
    return Refused(f"Done on {ok}; failed on {SIDE_NAME[side]}: {e}. The two copies may differ now: "
                   "check the contact and try again.")


def update(members, rec, action="edit", note="", expect=None):
    """Write an edited record to every copy of a person (one per side). Returns warnings.
    expect: {side: last-modified stamp} the caller read; refused when the contact changed since (the sync
    would otherwise write over an edit made while it ran)."""
    _one_per_side(members)
    _writable(*[m["side"] for m in members])
    with _hold(members):
        fresh = [(m, *_fresh(m)) for m in members]
        for m, raw, c in fresh:
            if expect and m["side"] in expect:
                now = raw.get("lastModifiedDateTime", "") if m["side"] == "microsoft" else c["updated"]
                if now != expect[m["side"]]:
                    raise Refused(f"it changed in {SIDE_NAME[m['side']]} while this ran; it is synced next time")
        _check(model.display_name(rec), *[c["name"] for _, _, c in fresh])
        _before.map = {(m["side"], m["id"]): raw for m, raw, _ in fresh}
        batch, warnings, done, upserted = uuid.uuid4().hex, [], [], []
        for m, raw, c in fresh:
            vid = _version(m["side"], m["id"], c["name"], action, before=raw, note=note, batch=batch)
            try:
                after, warn = _send(m["side"], m["id"], rec=rec, base=raw)
            except Exception as e:
                store.x("UPDATE versions SET note=? WHERE id=?", (f"{note} FAILED: {e}"[:400], vid))
                # the sync tries a failed write again on every run: keep only the newest failed try
                store.x("DELETE FROM versions WHERE side=? AND cid=? AND action=? AND id<? AND after IS NULL "
                        "AND note LIKE '% FAILED: %'", (m["side"], m["id"], action, vid))
                _notify(upserted=upserted)
                raise _partial(done, m["side"], e) from None
            store.x("UPDATE versions SET after=? WHERE id=?", (json.dumps(after), vid))
            done.append(m["side"])
            upserted.append((m["side"], after))
            warnings += [f"{SIDE_NAME[m['side']]}: {w}" for w in warn]
            log.info("%s %s on %s", action, c["name"], m["side"])
        try:
            _notify(upserted=upserted)
        finally:
            _before.map = None
        return warnings


def create(rec, sides=("microsoft", "google"), action="create", note=""):
    """Create the contact on the given sides. Returns ({side: new id}, warnings)."""
    _writable(*sides)
    with _hold([]):                 # a new contact: nothing existing to guard
        _check(model.display_name(rec))
        ids, warnings, upserted, batch = {}, [], [], uuid.uuid4().hex
        try:
            for side in sides:
                try:
                    after, warn = _send(side, None, rec=rec)
                except Exception as e:
                    raise _partial(list(ids), side, e) from None
                ids[side] = _id_of(side, after)
                if len(last_created) > 100:
                    last_created.clear()
                last_created[ids[side]] = after
                upserted.append((side, after))
                _version(side, ids[side], model.display_name(rec), action, after=after, note=note, batch=batch)
                warnings += warn
                log.info("%s %s on %s", action, model.display_name(rec), side)
        finally:
            _notify(upserted=upserted)
        return ids, warnings


def delete(members, also_saved=None, note=""):
    """Delete every copy of a person; both sides' data go to the recycle bin first. Returns the bin id.
    also_saved: {side: [raw]} for a copy that is already gone (sync: deleted in the other account),
    so the bin holds both sides."""
    also_saved = also_saved or {}
    _writable(*[m["side"] for m in members])
    with _hold(members):
        fresh = [(m, *_fresh(m)) for m in members]
        _check(*[c["name"] for _, _, c in fresh])
        ms_raw = [raw for m, raw, _ in fresh if m["side"] == "microsoft"] or list(also_saved.get("microsoft") or [])
        g_raw = [raw for m, raw, _ in fresh if m["side"] == "google"] or list(also_saved.get("google") or [])
        name = next((c["name"] for _, _, c in fresh if c["name"]), "(no name)")
        photos = {}
        for m, raw, _ in fresh:                       # keep the photos too: they aren't part of the contact data
            data = get_photo(m["side"], m["id"], raw)
            if data and m["side"] not in photos:
                photos[m["side"]] = base64.b64encode(data).decode()
        for side, data in (also_saved.get("photos") or {}).items():
            photos.setdefault(side, data)
        bin_id = store.x("INSERT INTO bin(ts, name, ms_raw, g_raw, ms_photo, g_photo) VALUES(?,?,?,?,?,?)",
                         (time.time(), name, json.dumps(ms_raw), json.dumps(g_raw),
                          photos.get("microsoft"), photos.get("google")))
        batch, done, removed = uuid.uuid4().hex, [], []
        try:
            for m, raw, c in fresh:
                vid = _version(m["side"], m["id"], c["name"], "delete", before=raw, note=(note + " " if note else "") + f"recycle bin #{bin_id}",
                               batch=batch)
                try:
                    try:
                        with net.writes_allowed():
                            if m["side"] == "microsoft":
                                msgraph.delete_contact(m["id"])
                            else:
                                google.delete_person(m["id"])
                    except net.HttpError as e:
                        if e.status not in (404, 410):
                            raise
                        log.info("%s was already gone on %s (an earlier try went through)", c["name"], m["side"])
                except Exception as e:
                    _failed_delete(bin_id, vid, m, removed, note, e)
                    raise _partial(done, m["side"], e) from None
                done.append(m["side"])
                removed.append((m["side"], m["id"]))
                log.info("deleted %s on %s (bin #%d)", c["name"], m["side"], bin_id)
        finally:
            _notify(removed=removed)
        return bin_id


def bin_only(name, ms_raws, g_raws, photos=None, note=""):
    """A recycle-bin row for a contact that is already gone from both accounts (deleted in both between two
    sync runs), from the last copies the sync kept, so it can still be restored."""
    ms_raws = [r for r in ms_raws or [] if r]
    g_raws = [r for r in g_raws or [] if r]
    if not ms_raws and not g_raws:
        return None
    photos = photos or {}
    return store.x("INSERT INTO bin(ts, name, ms_raw, g_raw, ms_photo, g_photo) VALUES(?,?,?,?,?,?)",
                   (time.time(), name or "(no name)", json.dumps(ms_raws), json.dumps(g_raws),
                    photos.get("microsoft"), photos.get("google")))


def _failed_delete(bin_id, vid, m, removed, note, e):
    """A delete stopped part-way. The recycle-bin row is written before anything is removed, so a copy
    always exists first. If nothing was deleted after all, the row goes away again: it must not offer to
    restore a contact that is still there. If one account was done and the other not, the row stays: it
    holds the only copy of the side that is gone."""
    store.x("UPDATE versions SET note=? WHERE id=?", (f"{note + ' ' if note else ''}delete FAILED: {e}"[:400], vid))
    # the sync tries a failed delete again on every run: keep only the newest failed try
    store.x("DELETE FROM versions WHERE side=? AND cid=? AND action='delete' AND id<? AND after IS NULL "
            "AND note LIKE '%delete FAILED: %'", (m["side"], m["id"], vid))
    if removed:
        return
    # Nothing was deleted, as far as the answers say. But a delete can go through with its answer lost:
    # only drop the bin row (so it doesn't offer to restore a contact that is there) when a read shows the
    # contact is still there; else it holds the only copy.
    try:
        _fresh(m)
    except net.HttpError as e2:
        if e2.status in (404, 410):
            return
        log.warning("couldn't check whether %s %s is still there: %s", m["side"], m["id"], e2)
        return
    except Exception as e2:
        log.warning("couldn't check whether %s %s is still there: %s", m["side"], m["id"], e2)
        return
    store.x("DELETE FROM bin WHERE id=?", (bin_id,))


def restore_bin(bin_id):
    """Put a deleted contact back in both accounts, each side from its own saved copy (as it was).
    A side with no saved copy is made from the other side's data. If one side fails, the other's
    new id is remembered, so trying again only finishes the missing side. Returns (ids, warnings)."""
    with _lock:
        row = (store.q("SELECT * FROM bin WHERE id=?", (bin_id,)) or [None])[0]
        if not row:
            raise Refused("No such item in the recycle bin.")
        if row["restored"]:
            raise Refused("Already restored.")
        saved = {"microsoft": json.loads(row["ms_raw"] or "[]"), "google": json.loads(row["g_raw"] or "[]")}
        _check(row["name"])
        try:
            ids = json.loads(row["note"] or "{}")
            ids = ids if isinstance(ids, dict) else {}
        except ValueError:
            ids = {}
        rec = _best_rec(saved["microsoft"], saved["google"])
        warnings, upserted, batch = [], [], uuid.uuid4().hex
        sides = [s for s in ("microsoft", "google") if s not in net.READ_ONLY_SIDES]
        for s in ("microsoft", "google"):
            if s not in sides:
                warnings.append(f"{SIDE_NAME[s]} is only read here (one-way sync), so only "
                                f"{SIDE_NAME[OTHER_SIDE[s]]} was restored")
        try:
            for side in sides:
                if ids.get(side):
                    continue                                   # done by an earlier, half-finished try
                try:
                    if saved[side]:
                        after, warn = _send(side, None, raw=saved[side][0])
                        if len(saved[side]) > 1:
                            # the person had several copies on this side: one copy comes back, with what
                            # only the others held added to it (0.17.0 brought back the first copy only)
                            first = _rec_of(side, after)
                            more = combine([first] + [_rec_of(side, r) for r in saved[side][1:]])
                            if more != first:
                                after, w2 = _send(side, _id_of(side, after), rec=more, base=after)
                                warn = list(warn) + list(w2)
                            warn = list(warn) + [f"{len(saved[side])} saved copies were combined into one"]
                    else:
                        after, warn = _send(side, None, rec=rec)
                except Exception as e:
                    raise _partial([s for s in ids if ids[s]], side, e) from None
                ids[side] = _id_of(side, after)
                store.x("UPDATE bin SET note=? WHERE id=?", (json.dumps(ids), bin_id))
                upserted.append((side, after))
                _version(side, ids[side], row["name"], "restore", after=after, note=f"from recycle bin #{bin_id}",
                         batch=batch)
                warnings += [f"{SIDE_NAME[side]}: {w}" for w in warn]
                photo = row[f"{'ms' if side == 'microsoft' else 'g'}_photo"] or \
                    row[f"{'g' if side == 'microsoft' else 'ms'}_photo"]       # its own photo, else the other side's
                if photo:
                    w = put_photo(side, ids[side], base64.b64decode(photo))
                    if w:
                        warnings.append(f"{SIDE_NAME[side]}: {w}")
            store.x("UPDATE bin SET restored=? WHERE id=?", (time.time(), bin_id))
        finally:
            # both sides back (now or over several tries): hand both copies over together, so the sync
            # links them as one person
            if ids.get("microsoft") and ids.get("google"):
                try:
                    upserted = [(s, _fresh({"side": s, "id": ids[s]})[0]) for s in ("microsoft", "google")]
                except Exception as e:
                    log.warning("couldn't re-read the restored copies: %s", e)
            _notify(upserted=upserted)
        return ids, warnings


OTHER_SIDE = {"microsoft": "google", "google": "microsoft"}


def _rec_of(side, raw):
    return model.editable(model.from_graph(raw) if side == "microsoft" else model.from_people(raw, {}))


def combine(recs):
    """One record from several copies of a person: the first one's values, empty fields filled from the
    others, and list entries (emails, phones, addresses) only the others had added at the end."""
    out = dict(recs[0])
    for r in recs[1:]:
        for f in model.EDIT_FIELDS:
            if f in ("emails", "phones", "addr"):
                key = (lambda x: x.strip().lower()) if f == "emails" else \
                      (lambda x: model._digits(x.get("value"))) if f == "phones" else \
                      (lambda x: model.addr_line(x).lower())
                have = {key(x) for x in out.get(f) or []}
                out[f] = list(out.get(f) or []) + [x for x in r.get(f) or [] if key(x) not in have]
            elif not out.get(f) and r.get(f):
                out[f] = r[f]
    return out


def _best_rec(ms_raws, g_raws):
    """Editable record from saved raw copies: the most recently changed side wins."""
    cands = [model.from_graph(r) for r in ms_raws] + [model.from_people(r, {}) for r in g_raws]
    if not cands:
        raise Refused("Nothing saved for this contact.")
    return model.editable(max(cands, key=lambda c: c.get("updated") or ""))


def restore_version(version_id, members):
    """Put back the state from before a change, on every copy of the person: each side from its
    own saved copy of that change; a side without one gets the other side's data."""
    _one_per_side(members)
    row = (store.q("SELECT * FROM versions WHERE id=?", (version_id,)) or [None])[0]
    if not row or not row["before"]:
        raise Refused("That version can't be restored.")
    same = store.q("SELECT * FROM versions WHERE batch=? AND before IS NOT NULL", (row["batch"],)) if row["batch"] else [row]
    saved = {r["side"]: json.loads(r["before"]) for r in same}
    rec = _best_rec([saved["microsoft"]] if "microsoft" in saved else [], [saved["google"]] if "google" in saved else [])
    with _hold(members):
        fresh = [(m, *_fresh(m)) for m in members]
        names = [c["name"] for _, _, c in fresh] + [model.display_name(rec)]
        _check(*names)
        batch, warnings, done, upserted = uuid.uuid4().hex, [], [], []
        for m, raw, c in fresh:
            vid = _version(m["side"], m["id"], c["name"], "restore", before=raw, note=f"version #{version_id}", batch=batch)
            try:
                if m["side"] in saved:
                    after, warn = _send(m["side"], m["id"], raw=saved[m["side"]], base=raw)
                else:
                    after, warn = _send(m["side"], m["id"], rec=rec, base=raw)
            except Exception as e:
                store.x("UPDATE versions SET note=? WHERE id=?", (f"version #{version_id} FAILED: {e}"[:400], vid))
                _notify(upserted=upserted)
                raise _partial(done, m["side"], e) from None
            store.x("UPDATE versions SET after=? WHERE id=?", (json.dumps(after), vid))
            done.append(m["side"])
            upserted.append((m["side"], after))
            warnings += [f"{SIDE_NAME[m['side']]}: {w}" for w in warn]
        _notify(upserted=upserted)
        return warnings


def patch_graph(cid, patch, name, note=""):
    """Change Outlook-only properties (e.g. categories) on one Microsoft contact, keeping a copy first."""
    _writable("microsoft")
    with _hold([{"side": "microsoft", "id": cid}]):
        _check(name)
        raw = msgraph.get_contact(cid)
        vid = _version("microsoft", cid, name, "cleanup", before=raw, note=note, batch=uuid.uuid4().hex)
        with net.writes_allowed():
            after = msgraph.update_contact(cid, patch)
        store.x("UPDATE versions SET after=? WHERE id=?", (json.dumps(after), vid))
    _notify(upserted=[("microsoft", after)])
    return after


def delete_label(group_rn, name):
    """Delete a Google label; its contacts are kept. Only with write mode "on".
    Google deletes a contact whose only group is the label being deleted, even with deleteContacts=false
    (seen 2026-11-17), so every member is first put in My Contacts and that is checked before the delete."""
    if mode() != "on":
        raise Refused("Deleting a label needs write mode “on”.")
    with _lock:
        members = google.group_members(group_rn)
        with net.writes_allowed():
            google.add_to_my_contacts(members)
        mine = set(google.group_members("contactGroups/myContacts"))
        missing = [m for m in members if m not in mine]
        if missing:
            raise Refused(f"{len(missing)} contacts in “{name}” couldn't be put in My Contacts, so the label was "
                          "left alone (deleting it would delete them).")
        _version("google", group_rn, name, "label delete",
                 note=f"label deleted; its {len(members)} contacts were kept (all in My Contacts first)")
        with net.writes_allowed():
            google.delete_group(group_rn)


def history(ids):
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return store.q(f"SELECT id, ts, side, cid, name, action, note, before IS NOT NULL AS has_before "
                   f"FROM versions WHERE cid IN ({marks}) ORDER BY id DESC LIMIT 200", tuple(ids))


def bin_items():
    rows = store.q("SELECT id, ts, name, restored, note, ms_raw, g_raw, "
                   "(ms_photo IS NOT NULL OR g_photo IS NOT NULL) AS has_photo FROM bin ORDER BY id DESC")
    reasons = bin_reasons()
    for r in rows:
        r["reason"] = reasons.get(r["id"], "")
    return rows


def bin_item(bin_id):
    row = (store.q("SELECT * FROM bin WHERE id=?", (bin_id,)) or [None])[0]
    if row:
        row["reason"] = bin_reasons().get(row["id"], "")
    return row


def bin_reasons():
    """bin id -> why it was deleted (deleted from the page, by the sync, merged by the cleanup...)."""
    import re
    out = {}
    for v in store.q("SELECT note FROM versions WHERE action='delete' AND note LIKE '%recycle bin #%'"):
        m = re.search(r"recycle bin #(\d+)", v["note"] or "")
        if m:
            why = v["note"][:m.start()].strip().rstrip(":")
            why = why.replace("sync: ", "Sync: ").replace("cleanup: ", "Cleanup: ")
            out.setdefault(int(m.group(1)), why or "Deleted from the Contacts page")
    return out


def prune():
    store.x("DELETE FROM bin WHERE ts < ?", (time.time() - BIN_DAYS * 86400,))


TEST_REC = {"given": "Contact-Sync", "middle": "", "family": "Test", "company": "Example Test Co",
            "title": "", "emails": ["contact-sync-test@example.com"],
            "phones": [{"value": "+1 (555) 555-0100", "type": "mobile"}],
            "addr": [{"type": "home", "street": "1 Example St", "city": "Springfield", "region": "CA",
                      "postal": "90000", "country": "USA"}],
            "birthday": "", "notes": "Made by contact-sync to test writing. Safe to delete."}
