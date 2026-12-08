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


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
