"""The work account: read only, copied one way into Google. Run: python tests/test_worksync.py"""
import copy
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_sync as f  # noqa: E402  (fake Microsoft/Google accounts; its own tests don't run on import)

import msgraph  # noqa: E402
import net  # noqa: E402
import store  # noqa: E402
import worksync  # noqa: E402
import writer  # noqa: E402

worksync.init()
WORKC, WTRASH = {}, {}
W = msgraph.WORK
W.status = lambda: {"state": "ok", "account": "me@work.example"}
W.fetch_all = lambda: ([copy.deepcopy(c) for c in WORKC.values()], [])


def w_get(cid):
    if cid in WORKC:
        return copy.deepcopy(WORKC[cid])
    if cid in WTRASH:
        return copy.deepcopy(WTRASH[cid])
    raise net.HttpError(404, "{}", cid)


W.get_contact = w_get
writes_to_work = []
f.set(sync_enabled=True)            # the work copy only runs while the sync is on
import sync  # noqa: E402
sync.set_meta("started", 1)          # and only for a database where "Start syncing" was done
_orig_request = net.request


def w_put(cid, **body):
    WORKC[cid] = dict(body, id=cid, parentFolderId="contacts", lastModifiedDateTime=f.tick())


def g_by(given):
    return [(rn, p) for rn, p in f.G.items() if (p.get("names") or [{}])[0].get("givenName") == given]


def wrun():
    rid = worksync.run()
    r = store.q("SELECT * FROM work_runs WHERE id=?", (rid,))[0]
    assert not r["error"], r["error"]
    return r


def test_work_copy():
    f.set(write_mode="on")
    # a person you already have in Google (personal), also in the work account
    f.g_put("people/c-pat", {"names": [{"givenName": "Pat", "familyName": "Pal"}],
                             "emailAddresses": [{"value": "pat@home.example"}],
                             "phoneNumbers": [{"value": "(555) 555-0150", "type": "mobile"}],
                             "biographies": [{"value": "my own note", "contentType": "TEXT_PLAIN"}]})
    w_put("W-pat", givenName="Pat", surname="Pal", displayName="Pat Pal", mobilePhone="(555) 555-0150",
          emailAddresses=[{"address": "pat@work.example"}], personalNotes="work note", companyName="Work Co")
    w_put("W-lance", givenName="Lance", surname="Work", displayName="Lance Work", mobilePhone="(555) 555-6863")
    before = copy.deepcopy(WORKC)

    r = wrun()
    assert (r["created"], r["linked_new"]) == (1, 1), dict(r)
    (lrn, lance), = g_by("Lance")
    assert lance["phoneNumbers"][0]["value"].endswith("6863")
    (_, pat), = g_by("Pat")
    emails = {e["value"] for e in pat["emailAddresses"]}
    assert emails == {"pat@home.example", "pat@work.example"}, emails     # work email added
    assert f.notes_g("people/c-pat") == "my own note"                      # your own data not overwritten
    assert pat["organizations"][0]["name"] == "Work Co"                    # empty field filled
    assert wrun()["created"] == 0 and wrun()["updated"] == 0               # nothing twice

    # changed in the work account -> Google
    w_put("W-lance", **{**WORKC["W-lance"], "jobTitle": "Buyer"})
    assert wrun()["updated"] == 1 and f.G[lrn]["organizations"][0]["title"] == "Buyer"
    # edit in Google stays, is never sent back
    f.edit_g(lrn, biographies=[{"value": "mine", "contentType": "TEXT_PLAIN"}])
    assert wrun()["updated"] == 0 and "personalNotes" not in WORKC["W-lance"]

    # gone from the work account: the copy it made is deleted, a person you had is only unlinked
    WTRASH["W-lance"] = dict(WORKC.pop("W-lance"), parentFolderId="deleteditems")
    WTRASH["W-pat"] = dict(WORKC.pop("W-pat"), parentFolderId="deleteditems")
    r = wrun()
    assert r["deleted"] == 1 and r["unlinked"] == 1, dict(r)
    assert lrn not in f.G and "people/c-pat" in f.G

    # you delete a Google copy: it is not copied again
    w_put("W-new", givenName="Nia", surname="New", displayName="Nia New", mobilePhone="(555) 555-0177")
    assert wrun()["created"] == 1
    (nrn, _), = g_by("Nia")
    f.G.pop(nrn)
    r = wrun()
    assert r["unlinked"] == 1 and not g_by("Nia") and wrun()["created"] == 0

    # the work account was never written (only this test's own edits)
    assert all(WORKC[k] == before[k] for k in WORKC if k in before)
    assert "Contacts.Read" in W.scopes and "ReadWrite" not in W.scopes


def test_test_mode_only_test_contacts():
    f.set(write_mode="test")
    w_put("W-t", givenName="Contact-Sync", surname="Test Work", displayName="Contact-Sync Test Work",
          mobilePhone="(555) 555-0188")
    w_put("W-x", givenName="Xena", surname="Real", displayName="Xena Real", mobilePhone="(555) 555-0189")
    r = wrun()
    assert r["created"] == 1 and g_by("Contact-Sync") and not g_by("Xena"), dict(r)
    f.set(write_mode="on")


def test_signed_out_does_nothing():
    W.status = lambda: {"state": "signed_out"}
    assert worksync.run() is None
    W.status = lambda: {"state": "ok"}


def test_one_run_at_a_time():
    """0.16.0 bug: the scheduler started a new work copy every 20 s while the first was still reading, and
    each parallel run created every new work contact again (2,300 duplicates in Google). A second run
    that starts while one is going must do nothing."""
    f.set(write_mode="on")
    w_put("W-par", givenName="Para", surname="Llel", displayName="Para Llel", mobilePhone="(555) 555-0190")
    orig = W.fetch_all
    nested = []

    def fetch_and_start_another():
        nested.append(worksync.run())        # like the scheduler's next tick: must be refused
        return orig()
    W.fetch_all = fetch_and_start_another
    try:
        assert worksync.running() is False
        r = wrun()
    finally:
        W.fetch_all = orig
    assert nested == [None] and r["created"] >= 1, (nested, dict(r))
    assert len(g_by("Para")) == 1, "a parallel run would have made a second copy"
    assert worksync.running() is False and wrun()["created"] == 0


def test_paused_or_cleanup_skips():
    """Pause means no copying at all, and the cleanup must never overlap the work copy."""
    f.set(write_mode="on")
    w_put("W-pause", givenName="Paula", surname="Pause", displayName="Paula Pause", mobilePhone="(555) 555-0191")
    f.set(sync_enabled=False)
    assert worksync.run() is None and not g_by("Paula")
    f.set(sync_enabled=True)
    writer.busy["cleanup"] = True
    assert worksync.run() is None and not g_by("Paula")
    writer.busy["cleanup"] = False
    assert wrun()["created"] == 1 and g_by("Paula")


def test_work_contacts_reach_microsoft_365():
    """0.16.0: the copy's own Google writes were marked seen / became the link base, so the two-way sync
    never carried a work contact (or a work-side change, or a delete) on to Microsoft 365."""
    f.set(write_mode="on")
    f.run()                                   # settle what the earlier tests left in Google
    ms_before = set(f.MS)
    w_put("W-carrie", givenName="Carrie", surname="On", displayName="Carrie On", mobilePhone="(555) 555-0192",
          emailAddresses=[{"address": "carrie@work.example"}])
    assert wrun()["created"] == 1
    r = f.run()
    assert r["created"] == 1, dict(r)
    (cid, carrie), = [(k, v) for k, v in f.MS.items() if k not in ms_before]
    assert carrie["givenName"] == "Carrie"
    (grn, _), = g_by("Carrie")
    assert store.q("SELECT 1 FROM links WHERE ms_id=? AND g_id=?", (cid, grn)), "two-way link missing"
    # a change in the work account goes Google -> Microsoft 365 too
    w_put("W-carrie", **{**WORKC["W-carrie"], "jobTitle": "Buyer"})
    assert wrun()["updated"] == 1
    assert f.run()["updated"] == 1 and f.MS[cid]["jobTitle"] == "Buyer"
    # deleted in the work account: the Google copy goes, and the two-way sync then removes the Microsoft 365 copy
    WTRASH["W-carrie"] = dict(WORKC.pop("W-carrie"), parentFolderId="deleteditems")
    assert wrun()["deleted"] == 1 and grn not in f.G
    r = f.run()
    assert r["deleted"] == 1 and cid not in f.MS, dict(r)


def test_first_link_keeps_your_own_entries():
    """Linking a work contact to a person you already have adds the work entries after yours and never
    drops your address of the same kind (0.16.0 replaced it)."""
    f.set(write_mode="on")
    f.g_put("people/c-own", {"names": [{"givenName": "Owen", "familyName": "Own"}],
                             "emailAddresses": [{"value": "owen@home.example"}],
                             "phoneNumbers": [{"value": "(555) 555-0193", "type": "mobile"}],
                             "addresses": [{"type": "home", "streetAddress": "1 My Own St", "city": "Hometown"}]})
    w_put("W-own", givenName="Owen", surname="Own", displayName="Owen Own", mobilePhone="(555) 555-0193",
          emailAddresses=[{"address": "owen@work.example"}],
          homeAddress={"street": "9 Work Knows St", "city": "Worktown"})
    assert wrun()["linked_new"] == 1
    g = f.G["people/c-own"]
    assert [e["value"] for e in g["emailAddresses"]] == ["owen@home.example", "owen@work.example"]
    streets = [a.get("streetAddress") for a in g["addresses"]]
    assert streets == ["1 My Own St", "9 Work Knows St"], streets


def test_new_work_contact_is_not_linked_to_a_trashed_google_contact():
    f.set(write_mode="on")
    f.g_put("people/c-trash", {"names": [{"givenName": "Tess", "familyName": "Trash"}],
                               "phoneNumbers": [{"value": "(555) 555-0194", "type": "mobile"}]})
    f.G["people/c-trash"]["metadata"]["deleted"] = True        # trashed, but the list still shows it
    w_put("W-tess", givenName="Tess", surname="Trash", displayName="Tess Trash", mobilePhone="(555) 555-0194")
    r = wrun()
    assert r["created"] == 1 and r["linked_new"] == 0, dict(r)
    lk, = store.q("SELECT g_id FROM work_links WHERE work_id='W-tess'")
    assert lk["g_id"] != "people/c-trash" and len(g_by("Tess")) == 2
    f.G.pop("people/c-trash")


def test_too_many_deletes_are_held_back():
    f.set(write_mode="on", sync_max_deletes=1)
    for i in range(3):
        w_put(f"W-del{i}", givenName=f"Del{i}", surname="Eted", displayName=f"Del{i} Eted", mobilePhone=f"(555) 555-02{i:02d}")
    assert wrun()["created"] == 3
    for i in range(3):
        WTRASH[f"W-del{i}"] = dict(WORKC.pop(f"W-del{i}"), parentFolderId="deleteditems")
    r = wrun()
    assert r["deleted"] == 0 and r["skipped"] == 3 and "held back 3 deletes" in r["log"] and "Del0 Eted" in r["blocked"], dict(r)
    assert all(g_by(f"Del{i}") for i in range(3))
    rid = worksync.run(allow_deletes=True)
    r = store.q("SELECT * FROM work_runs WHERE id=?", (rid,))[0]
    assert r["deleted"] == 3 and not any(g_by(f"Del{i}") for i in range(3)), dict(r)
    f.set(sync_max_deletes=10)


def test_moved_to_another_work_folder_keeps_the_copy():
    """Outlook gives a moved contact a new id: the link follows it, nothing is deleted or created twice."""
    f.set(write_mode="on")
    w_put("W-mov", givenName="Mo", surname="Ved", displayName="Mo Ved", mobilePhone="(555) 555-0195")
    assert wrun()["created"] == 1
    (grn, _), = g_by("Mo")
    WORKC["W-mov2"] = dict(WORKC.pop("W-mov"), id="W-mov2", parentFolderId="folder2", jobTitle="Mover")
    r = wrun()
    assert (r["deleted"], r["created"], r["unlinked"]) == (0, 0, 0) and "moved" in r["log"], dict(r)
    assert store.q("SELECT 1 FROM work_links WHERE work_id='W-mov2' AND g_id=? AND created=1", (grn,))
    assert r["updated"] == 1 and f.G[grn]["organizations"][0]["title"] == "Mover"
    assert len(g_by("Mo")) == 1


def test_same_person_in_two_work_folders_is_copied_once():
    f.set(write_mode="on")
    w_put("W-twin-a", givenName="Tina", surname="Twin", displayName="Tina Twin", mobilePhone="(555) 555-0196")
    w_put("W-twin-b", givenName="Tina", surname="Twin", displayName="Tina Twin", mobilePhone="(555) 555-0196",
          parentFolderId="folder2")
    r = wrun()
    assert r["created"] == 1 and r["skipped"] == 1 and len(g_by("Tina")) == 1, dict(r)
    assert wrun()["created"] == 0 and len(g_by("Tina")) == 1


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
