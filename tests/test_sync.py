"""Sync engine against fake accounts. Run: python tests/test_sync.py"""
import copy
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
import google  # noqa: E402
import msgraph  # noqa: E402
import net  # noqa: E402
import par  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
import writer  # noqa: E402

store.init()
writer.init()
sync.init()
writer.listener = sync.after_write          # as in main.py

MS, G, TRASH = {}, {}, {}          # TRASH: Outlook's Deleted Items
HIDE = set()                       # ids Google's list doesn't show yet (lag)
CLOCK = [0]


def tick():
    CLOCK[0] += 1
    return f"2026-02-01T00:{CLOCK[0] // 60:02d}:{CLOCK[0] % 60:02d}Z"


def _notfound(url):
    return net.HttpError(404, '{"error":"not found"}', url)


# ---- fake Microsoft ----
def ms_put(cid, body):
    MS[cid] = dict(copy.deepcopy(body), id=cid, parentFolderId="contacts", lastModifiedDateTime=tick())
    return copy.deepcopy(MS[cid])


def ms_get(cid):
    if cid in MS:
        return copy.deepcopy(MS[cid])
    if cid in TRASH:
        return copy.deepcopy(TRASH[cid])
    raise _notfound(cid)


msgraph.fetch_all = lambda: ([copy.deepcopy(c) for c in MS.values()], [])
msgraph.get_contact = ms_get
msgraph.create_contact = lambda body: ms_put(f"AAM{len(MS) + len(TRASH) + 1}x{CLOCK[0]}", body)
msgraph.update_contact = lambda cid, body: ms_put(cid, {**MS[cid], **body})


def ms_delete(cid):
    TRASH[cid] = dict(MS.pop(cid), parentFolderId="deleteditems")


msgraph.delete_contact = ms_delete


# ---- fake Google ----
def g_put(rn, body):
    G[rn] = dict(copy.deepcopy(body), resourceName=rn, etag=f"e{CLOCK[0]}",
                 metadata={"sources": [{"type": "CONTACT", "updateTime": tick()}]})
    return copy.deepcopy(G[rn])


def g_get(rn):
    if rn in G:
        return copy.deepcopy(G[rn])
    raise _notfound(rn)


def g_update(rn, body, fields):
    assert body["etag"] == G[rn]["etag"]
    cur = dict(G[rn])
    for f in fields.split(","):
        cur[f] = copy.deepcopy(body.get(f, []))
    return g_put(rn, cur)


google.fetch_all = lambda: ([copy.deepcopy(p) for rn, p in G.items() if rn not in HIDE], [])
google.get_person = g_get
google.create_person = lambda body: g_put(f"people/c{len(G) + 100}x{CLOCK[0]}", body)
google.update_person = g_update
google.add_to_my_contacts = lambda rns: None          # fake: never the real Google
google.delete_person = lambda rn: G.pop(rn)


# ---- helpers ----
def person(name, email, phone, notes=""):
    first, last = name.split(" ", 1)
    ms = ms_put(f"AAM-{email}", {"givenName": first, "surname": last, "displayName": name,
                                 "emailAddresses": [{"address": email, "name": email}], "mobilePhone": phone,
                                 "personalNotes": notes})
    g = g_put(f"people/c-{email}", {"names": [{"givenName": first, "familyName": last}],
                                    "emailAddresses": [{"value": email}],
                                    "phoneNumbers": [{"value": phone, "type": "mobile"}],
                                    "biographies": [{"value": notes, "contentType": "TEXT_PLAIN"}] if notes else []})
    return ms["id"], g["resourceName"]


def edit_ms(cid, **kw):
    ms_put(cid, {**MS[cid], **kw})


def edit_g(rn, **kw):
    g_put(rn, {**G[rn], **kw})


def notes_g(rn):
    return (G[rn].get("biographies") or [{}])[0].get("value", "")


def set(**kw):
    s = store.load_settings()
    s.update(kw)
    store.save_settings(s)


def last_run():
    return store.q("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1")[0]


def run(**kw):
    sync.run("test", **kw)
    r = last_run()
    assert not r["error"], r["error"]
    return r


# ---- the story ----
def test_sync():
    set(write_mode="on")
    t_ms, t_g = person("Contact-Sync Test", "test@example.com", "(555) 555-0100", "first")
    j_ms, j_g = person("Jane Example", "jane@example.com", "(555) 555-0101")
    ms_put("AAM-solo", {"givenName": "Solo", "surname": "Example", "displayName": "Solo Example",
                        "emailAddresses": [{"address": "solo@example.com"}]})
    assert sync.start() == 2
    r = run()
    assert (r["updated"], r["created"], r["deleted"]) == (0, 0, 0), dict(r)
    assert not any(c.get("givenName") == "Solo" for c in G.values()), "pre-existing one-sided contact was copied"

    # changed in Outlook -> Google
    edit_ms(t_ms, personalNotes="changed in outlook")
    r = run()
    assert r["updated"] == 1 and notes_g(t_g) == "changed in outlook"
    assert run()["updated"] == 0, "no ping-pong"

    # changed in Google -> Outlook
    edit_g(j_g, phoneNumbers=[{"value": "(555) 555-0199", "type": "mobile"}])
    run()
    assert MS[j_ms]["mobilePhone"] == "(555) 555-0199"

    # different fields changed on each side: both kept
    edit_ms(j_ms, jobTitle="Owner")
    edit_g(j_g, biographies=[{"value": "from google", "contentType": "TEXT_PLAIN"}])
    run()
    assert MS[j_ms]["jobTitle"] == "Owner" and MS[j_ms]["personalNotes"] == "from google"
    assert G[j_g]["organizations"][0]["title"] == "Owner" and notes_g(j_g) == "from google"

    # same field on both: newer wins, older value in the conflict log
    edit_g(j_g, biographies=[{"value": "older google", "contentType": "TEXT_PLAIN"}])
    edit_ms(j_ms, personalNotes="newer outlook")
    r = run()
    assert r["conflicts"] == 1 and notes_g(j_g) == "newer outlook" and MS[j_ms]["personalNotes"] == "newer outlook"
    cf = sync.recent_conflicts()[0]
    assert cf["kept_side"] == "microsoft" and json.loads(cf["lost_value"]) == "older google"

    # new in Google -> copied to Outlook and linked
    g_put("people/c-new", {"names": [{"givenName": "New", "familyName": "Person"}],
                           "emailAddresses": [{"value": "new@example.com"}]})
    r = run()
    assert r["created"] == 1 and any(c.get("surname") == "Person" for c in MS.values())
    assert run()["created"] == 0

    # new in Outlook that matches the old one-sided Google... (here: a new Google + new Outlook pair) -> linked, not copied
    g_put("people/c-pair", {"names": [{"givenName": "Pat", "familyName": "Pair"}], "emailAddresses": [{"value": "pat@example.com"}]})
    ms_put("AAM-pair", {"givenName": "Pat", "surname": "Pair", "displayName": "Pat Pair",
                        "emailAddresses": [{"address": "pat@example.com"}]})
    r = run()
    assert r["linked_new"] == 1 and r["created"] == 0, dict(r)
    assert sum(1 for c in MS.values() if c.get("surname") == "Pair") == 1

    # Google's list lags: a linked contact missing from the list but still there is NOT deleted
    HIDE.add(t_g)
    r = run()
    assert r["deleted"] == 0 and t_ms in MS
    HIDE.clear()

    # deleted in Outlook (goes to Deleted Items) -> deleted in Google, both copies in the bin
    ms_delete(j_ms)
    r = run()
    assert r["deleted"] == 1 and j_g not in G
    item = writer.bin_items()[0]
    assert json.loads(item["ms_raw"]) and json.loads(item["g_raw"]) and item["name"]

    # restoring it links the two new copies again
    ids, _ = writer.restore_bin(item["id"])
    assert store.q("SELECT 1 FROM links WHERE ms_id=? AND g_id=?", (ids["microsoft"], ids["google"]))
    assert run()["updated"] == 0

    # a page edit becomes the new base: the next run copies nothing
    lk = store.q("SELECT * FROM links WHERE ms_id=?", (t_ms,))[0]
    rec = sync.rec_of("microsoft", MS[t_ms])
    writer.listener = sync.after_write
    try:
        writer.update([{"side": "microsoft", "id": t_ms}, {"side": "google", "id": t_g}], dict(rec, notes="page edit"))
    finally:
        writer.listener = sync.after_write
    assert run()["updated"] == 0 and notes_g(t_g) == "page edit"

    # mass-delete safety stop
    set(sync_max_deletes=1)
    a = person("Contact-Sync Test A", "a@example.com", "(555) 555-0111")
    b = person("Contact-Sync Test B", "b@example.com", "(555) 555-0112")
    run()                                                 # links them as new pairs
    ms_delete(a[0])
    ms_delete(b[0])
    r = run()
    assert r["deleted"] == 0 and r["blocked"] and a[1] in G and b[1] in G
    r = run(allow_deletes=True)
    assert r["deleted"] == 2 and a[1] not in G and b[1] not in G
    set(sync_max_deletes=10)

    # test mode: real contacts are skipped, test contacts still sync
    set(write_mode="test")
    p_ms = next(c["id"] for c in MS.values() if c.get("surname") == "Pair")
    edit_ms(p_ms, personalNotes="should wait")
    edit_ms(t_ms, personalNotes="test mode works")
    r = run()
    assert r["skipped"] >= 1 and notes_g(t_g) == "test mode works"
    p_g = next(rn for rn, p in G.items() if (p.get("names") or [{}])[0].get("familyName") == "Pair")
    assert notes_g(p_g) != "should wait"
    set(write_mode="on")
    run()
    assert notes_g(p_g) == "should wait", "skipped change should go through once writing is on"

    # outage guard: a side that suddenly reads nearly empty changes nothing
    for i in range(10):
        person(f"Contact-Sync Bulk {i}", f"bulk{i}@example.com", f"(555) 555-02{i:02d}")
    run()
    saved = dict(G)
    G.clear()
    sync.run("test")
    assert "returned only 0" in last_run()["error"] and MS, "outage treated as deletes"
    G.update(saved)
    assert run()["deleted"] == 0


def test_robustness():
    set(write_mode="on")
    # a broken half link (one side gone) is cleaned up, not a crash
    store.x("INSERT INTO links(ms_id, g_id, name) VALUES(?,?,?)", ("AAM-ghost", None, "Ghost Example"))
    r = run()
    assert not store.q("SELECT 1 FROM links WHERE ms_id='AAM-ghost'") and "broken link" in r["log"]
    # one contact Google rejects doesn't stop the others
    x = person("Contact-Sync Bad", "bad@example.com", "(555) 555-0601")
    y = person("Contact-Sync Good", "good@example.com", "(555) 555-0602")
    run()
    edit_ms(x[0], personalNotes="will fail")
    edit_ms(y[0], personalNotes="goes through")
    real = google.update_person

    def picky(rn, body, fields):
        if rn == x[1]:
            raise net.HttpError(400, '{"error":"bad field"}', rn)
        return real(rn, body, fields)
    google.update_person = picky
    try:
        r = run()
    finally:
        google.update_person = real
    assert notes_g(y[1]) == "goes through" and "failed on Google" in r["log"] and r["error"] is None, r["log"]
    # a cleanup that is running makes sync runs skip
    writer.busy["cleanup"] = True
    try:
        assert sync.run("test") is None
    finally:
        writer.busy["cleanup"] = False
    # newest edit: real time compare (fractional seconds)
    assert sync._when("2026-01-01T00:00:00.5Z") > sync._when("2026-01-01T00:00:00Z")


def test_deleted_and_added_again_stays_in_both():
    """A contact deleted and typed in again between two runs is the same person under a new id. Nothing may
    be deleted (0.14.2 deleted the Outlook copy, linked the new contact to it, and deleted that on the next run)."""
    set(write_mode="on")
    a_ms, a_g = person("Contact-Sync Again", "again@example.com", "(555) 555-0701", "old notes")
    run()
    assert store.q("SELECT 1 FROM links WHERE ms_id=? AND g_id=?", (a_ms, a_g))
    bin_before = len(writer.bin_items())
    G.pop(a_g)                                          # deleted in Google ...
    new = g_put("people/c-again2", {"names": [{"givenName": "Contact-Sync", "familyName": "Again"}],
                                    "emailAddresses": [{"value": "again@example.com"}]})["resourceName"]   # ... and added again
    r = run()
    assert r["deleted"] == 0 and a_ms in MS and new in G and "Kept" in r["log"], r["log"]
    assert store.q("SELECT 1 FROM links WHERE ms_id=? AND g_id=?", (a_ms, new)), "the link did not move to the new copy"
    assert MS[a_ms]["personalNotes"] == "old notes" and len(writer.bin_items()) == bin_before
    r = run()
    assert (r["deleted"], r["updated"], r["created"]) == (0, 0, 0) and a_ms in MS and new in G, dict(r)
    edit_g(new, biographies=[{"value": "new notes", "contentType": "TEXT_PLAIN"}])     # and it syncs as usual
    run()
    assert MS[a_ms]["personalNotes"] == "new notes"


def test_new_contact_is_never_linked_to_a_copy_deleted_in_the_same_run():
    set(write_mode="on")
    b_ms, b_g = person("Contact-Sync Gone", "gone@example.com", "(555) 555-0702")
    run()
    G.pop(b_g)                                          # really deleted in Google
    # A new contact with the same number but no name. It is not taken for the deleted person, so the Outlook
    # copy goes to the bin; the new-contact step would match it by number, and must not pick that deleted copy.
    other = g_put("people/c-nameless", {"phoneNumbers": [{"value": "(555) 555-0702", "type": "mobile"}]})["resourceName"]
    r = run()
    assert r["deleted"] == 1 and b_ms not in MS, r["log"]
    assert not store.q("SELECT 1 FROM links WHERE ms_id=?", (b_ms,)), "linked to a copy that was just deleted"
    r = run()
    assert r["deleted"] == 0 and other in G, "the new contact was deleted one run later"


def test_new_contact_is_not_linked_to_a_match_that_is_already_gone():
    set(write_mode="on")
    # Google's list still shows a contact that was deleted a moment ago (lists can be behind)
    stale = {"resourceName": "people/c-stale", "names": [{"givenName": "Contact-Sync", "familyName": "Stale"}],
             "emailAddresses": [{"value": "stale@example.com"}], "etag": "e0",
             "metadata": {"sources": [{"type": "CONTACT", "updateTime": tick()}]}}
    store.x("INSERT OR IGNORE INTO seen(side, id, ts) VALUES('google', 'people/c-stale', 0)")
    real_fetch = google.fetch_all
    google.fetch_all = lambda: (real_fetch()[0] + [copy.deepcopy(stale)], [])
    ms_put("AAM-stale", {"givenName": "Contact-Sync", "surname": "Stale", "displayName": "Contact-Sync Stale",
                         "emailAddresses": [{"address": "stale@example.com"}]})
    try:
        r = run()
    finally:
        google.fetch_all = real_fetch
    assert r["linked_new"] == 0 and r["created"] == 1, dict(r)
    assert not store.q("SELECT 1 FROM links WHERE g_id='people/c-stale'"), "linked to a copy that is gone"
    assert run()["deleted"] == 0 and "AAM-stale" in MS


def test_moved_to_another_outlook_folder_is_not_a_delete():
    """Outlook gives a contact a new id when it moves to another folder: the old id reads as gone and the same
    contact shows up as a new one. The link follows it and the Google copy stays (0.14.2 deleted both)."""
    set(write_mode="on")
    m_ms, m_g = person("Contact-Sync Mover", "mover@example.com", "(555) 555-0703", "likes tea")
    run()
    bin_before = len(writer.bin_items())
    moved = dict(MS.pop(m_ms), id="AAM-mover-in-folder-2")
    MS[moved["id"]] = moved                             # the same contact under a new id
    r = run()
    assert (r["deleted"], r["created"]) == (0, 0) and m_g in G and "Kept" in r["log"], r["log"]
    assert store.q("SELECT 1 FROM links WHERE ms_id=? AND g_id=?", (moved["id"], m_g)), "the link did not follow the move"
    assert len(writer.bin_items()) == bin_before
    edit_ms(moved["id"], personalNotes="edited after the move")
    run()
    assert notes_g(m_g) == "edited after the move"
    # moved again and edited before the next run: still the same person (same email, same name), nothing deleted
    again = dict(MS.pop(moved["id"]), id="AAM-mover-in-folder-3", jobTitle="Owner")
    MS[again["id"]] = again
    r = run()
    assert r["deleted"] == 0 and m_g in G and again["id"] in MS, r["log"]
    assert store.q("SELECT 1 FROM links WHERE ms_id=? AND g_id=?", (again["id"], m_g))
    # a contact with a name is not taken for a nameless one that happens to share its number
    assert not sync._same_name({"name": "Jane Example"}, {"name": ""}) and sync._same_name({"name": ""}, {"name": ""})


def test_a_failed_write_is_tried_again():
    """0.14.2 recorded both sides as in step after a failed write, so the edit was never copied."""
    set(write_mode="on")
    x_ms, x_g = person("Contact-Sync Retry", "retry@example.com", "(555) 555-0704")
    run()
    # both sides changed (different fields); the write to Outlook fails once, after Google's went through
    edit_ms(x_ms, jobTitle="Owner")
    edit_g(x_g, biographies=[{"value": "from google", "contentType": "TEXT_PLAIN"}])
    real = msgraph.update_contact

    def down(cid, body):
        raise net.HttpError(503, '{"error":"busy"}', cid)
    msgraph.update_contact = down
    try:
        r = run()
    finally:
        msgraph.update_contact = real
    assert "failed on Microsoft 365" in r["log"] and G[x_g]["organizations"][0]["title"] == "Owner", r["log"]
    assert MS[x_ms].get("personalNotes") != "from google"
    r = run()
    assert MS[x_ms]["personalNotes"] == "from google" and r["conflicts"] == 0, r["log"]
    assert G[x_g]["organizations"][0]["title"] == "Owner" and notes_g(x_g) == "from google"
    assert run()["updated"] == 0
    # one side changed and the other account refuses it: tried on every run, with one failed row in the
    # history (not one per run), and copied as soon as the account takes it
    edit_ms(x_ms, jobTitle="Boss")
    real_g = google.update_person

    def refuse(rn, body, fields):
        raise net.HttpError(400, '{"error":"bad field"}', rn)
    google.update_person = refuse
    try:
        for _ in range(3):
            assert "failed on Google" in run()["log"]
    finally:
        google.update_person = real_g
    failed = store.q("SELECT id FROM versions WHERE cid=? AND note LIKE '% FAILED: %'", (x_g,))
    assert len(failed) == 1, failed
    run()
    assert G[x_g]["organizations"][0]["title"] == "Boss"


def test_api_key_run_stays_on_test_contacts():
    """`with writer.test_only()` (every API-key call) must also hold in the sync's worker threads:
    0.14.2 wrote real contacts there."""
    set(write_mode="on")
    assert par.run_all(lambda i: writer.tests_only(), range(6), n=3) == [False] * 6
    with writer.test_only():
        assert par.run_all(lambda i: writer.tests_only(), range(6), n=3) == [True] * 6
    assert not writer.tests_only()
    real_ms, real_g = person("Dora Real", "dora@example.com", "(555) 555-0705")
    t_ms, t_g = person("Contact-Sync Test Api", "api@example.com", "(555) 555-0706")
    run()
    edit_ms(real_ms, personalNotes="a real contact")
    edit_ms(t_ms, personalNotes="a test contact")
    with writer.test_only():
        sync.run("api")
    r = last_run()
    assert not r["error"] and r["skipped"] >= 1, dict(r)
    assert notes_g(real_g) == "" and notes_g(t_g) == "a test contact", r["log"]
    run()                                               # an ordinary run copies it
    assert notes_g(real_g) == "a real contact"


def _emails_g(rn):
    return [e["value"] for e in G[rn].get("emailAddresses") or []]


def _emails_ms(cid):
    return [e["address"] for e in MS[cid].get("emailAddresses") or []]


def test_an_email_edit_keeps_the_other_sides_own_entries():
    """Outlook holds 3 emails, Google more. 0.14.2 copied a changed list whole: fixing one address in Outlook
    deleted Google's 4th and 5th."""
    set(write_mode="on")
    e = [f"lists{n}@example.com" for n in range(1, 7)]
    ms = ms_put("AAM-lists", {"givenName": "Contact-Sync", "surname": "Lists", "displayName": "Contact-Sync Lists",
                              "emailAddresses": [{"address": x, "name": x} for x in e[:3]]})["id"]
    g = g_put("people/c-lists", {"names": [{"givenName": "Contact-Sync", "familyName": "Lists"}],
                                 "emailAddresses": [{"value": x} for x in e[:5]]})["resourceName"]
    assert run()["linked_new"] == 1 and run()["updated"] == 0
    # one address corrected in Outlook: Google gets the correction and keeps its 4th and 5th
    edit_ms(ms, emailAddresses=[{"address": x} for x in (e[0], "fixed@example.com", e[2])])
    r = run()
    assert r["updated"] == 1 and _emails_g(g) == [e[0], "fixed@example.com", e[2], e[3], e[4]], _emails_g(g)
    assert run()["updated"] == 0, "no ping-pong"
    # one removed in Outlook: removed in Google too, and only that one
    edit_ms(ms, emailAddresses=[{"address": x} for x in (e[0], "fixed@example.com")])
    run()
    assert _emails_g(g) == [e[0], "fixed@example.com", e[3], e[4]], _emails_g(g)
    # one added in Google: Outlook takes what it has room for and the run says what it left out
    edit_g(g, emailAddresses=G[g]["emailAddresses"] + [{"value": e[5]}])
    r = run()
    assert _emails_ms(ms) == [e[0], "fixed@example.com", e[3]] and "Outlook keeps 3 emails" in r["log"], r["log"]
    assert len(_emails_g(g)) == 5 and run()["updated"] == 0
    # both sides changed the list between two runs: the newer list first, and nothing only the other side has is lost
    edit_g(g, emailAddresses=G[g]["emailAddresses"] + [{"value": "late@example.com"}])
    edit_ms(ms, emailAddresses=[{"address": x} for x in ("newer@example.com", "fixed@example.com", e[3])])
    r = run()
    assert r["conflicts"] == 1, r["log"]
    assert _emails_g(g) == ["newer@example.com", "fixed@example.com", e[3], e[4], e[5], "late@example.com"], _emails_g(g)
    assert _emails_ms(ms) == ["newer@example.com", "fixed@example.com", e[3]]
    assert run()["updated"] == 0


def test_a_phone_edit_keeps_the_other_sides_own_numbers():
    set(write_mode="on")
    ms = ms_put("AAM-phones", {"givenName": "Contact-Sync", "surname": "Phones", "displayName": "Contact-Sync Phones",
                               "mobilePhone": "(555) 555-0801", "homePhones": ["(555) 555-0802"]})["id"]
    g = g_put("people/c-phones", {"names": [{"givenName": "Contact-Sync", "familyName": "Phones"}],
                                  "phoneNumbers": [{"value": "+1 555-555-0801", "type": "mobile"},
                                                   {"value": "555.555.0802", "type": "home"},
                                                   {"value": "(555) 555-0803", "type": "Cottage"},
                                                   {"value": "(555) 555-0804", "type": "other"}]})["resourceName"]
    assert run()["linked_new"] == 1
    edit_ms(ms, homePhones=["(555) 555-0899"])              # the home number changed in Outlook
    run()
    got = {p["value"]: p["type"] for p in G[g]["phoneNumbers"]}
    assert got == {"(555) 555-0801": "mobile", "(555) 555-0899": "home", "(555) 555-0803": "Cottage",
                   "(555) 555-0804": "other"}, got
    assert run()["updated"] == 0
    # the same number written another way is one number, not two
    assert sync._item_key("phones", {"value": "+1 555-555-0801"}) == sync._item_key("phones", {"value": "(555) 555-0801"})
    assert sync._item_key("phones", {"value": "030 12 34"}) == sync._item_key("phones", {"value": "0301234"})


def test_an_address_edit_keeps_the_other_sides_own_addresses():
    """Outlook holds one address of a kind. Google's second work address, and an address only Outlook has,
    stay where they are when an address is edited on the other side."""
    set(write_mode="on")
    where = lambda street: {"street": street, "city": "Springfield", "state": "CA", "postalCode": "90000",
                            "countryOrRegion": "United States"}
    g_where = lambda kind, street: {"type": kind, "streetAddress": street, "city": "Springfield", "region": "CA",
                                    "postalCode": "90000", "country": "United States"}
    ms = ms_put("AAM-addr", {"givenName": "Contact-Sync", "surname": "Places", "displayName": "Contact-Sync Places",
                             "emailAddresses": [{"address": "places@example.com"}],
                             "homeAddress": where("1 Home Rd"), "businessAddress": where("12 Main St"),
                             "otherAddress": where("7 Lake Ln")})["id"]
    g = g_put("people/c-addr", {"names": [{"givenName": "Contact-Sync", "familyName": "Places"}],
                                "emailAddresses": [{"value": "places@example.com"}],
                                "addresses": [g_where("home", "1 Home Rd"), g_where("work", "12 Main St"),
                                              g_where("work", "99 Depot Rd")]})["resourceName"]
    assert run()["linked_new"] == 1
    streets = lambda: sorted((a["type"], a["streetAddress"]) for a in G[g]["addresses"])
    # the home address changed in Google: Outlook takes it and keeps the "other" address only it has
    edit_g(g, addresses=[dict(a, streetAddress="2 Home Rd") if a["type"] == "home" else a for a in G[g]["addresses"]])
    run()
    assert MS[ms]["homeAddress"]["street"] == "2 Home Rd" and MS[ms]["otherAddress"]["street"] == "7 Lake Ln"
    assert MS[ms]["businessAddress"]["street"] == "12 Main St" and len(G[g]["addresses"]) == 3
    assert run()["updated"] == 0
    # the work address corrected in Outlook: Google's second work address stays
    edit_ms(ms, businessAddress=where("14 Main St"))
    run()
    assert streets() == [("home", "2 Home Rd"), ("other", "7 Lake Ln"), ("work", "14 Main St"),
                         ("work", "99 Depot Rd")], streets()
    assert run()["updated"] == 0
    # the work address deleted in Outlook: that one goes in Google, the second work address stays
    edit_ms(ms, businessAddress={})
    run()
    assert streets() == [("home", "2 Home Rd"), ("other", "7 Lake Ln"), ("work", "99 Depot Rd")], streets()
    # the only home address deleted in Outlook: deleted in Google too
    edit_ms(ms, homeAddress={})
    run()
    assert streets() == [("other", "7 Lake Ln"), ("work", "99 Depot Rd")], streets()
    assert run()["updated"] == 0

if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
