"""One-way sync (ONE_WAY=microsoft-to-google): Microsoft 365 is only read. Run: python tests/test_oneway.py"""
import os
import sys

os.environ["ONE_WAY"] = "microsoft-to-google"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_sync as f  # noqa: E402  (the fake accounts and helpers; its own tests don't run on import)

net, sync, writer, msgraph = f.net, f.sync, f.writer, f.msgraph
MS, G = f.MS, f.G


def ms_names():
    return sorted(c.get("displayName") for c in MS.values())


def g_names():
    return sorted(" ".join(x for x in ((p.get("names") or [{}])[0].get("givenName"),
                                       (p.get("names") or [{}])[0].get("familyName")) if x) for p in G.values())


def test_config():
    assert net.READ_ONLY_SIDES == {"microsoft"} and sync.one_way()
    assert "Contacts.Read" in msgraph.SCOPES and "ReadWrite" not in msgraph.SCOPES
    try:
        net.check_allowed("PATCH", "https://graph.microsoft.com/v1.0/me/contacts/x")
        raise AssertionError("a Microsoft write got through")
    except net.WriteBlocked:
        pass
    with net.writes_allowed():          # not even inside the writer's own block
        try:
            net.check_allowed("POST", "https://graph.microsoft.com/v1.0/me/contacts")
            raise AssertionError("a Microsoft write got through")
        except net.WriteBlocked:
            pass
    net.check_allowed("POST", "https://login.microsoftonline.com/organizations/oauth2/v2.0/token")   # sign-in ok


def test_one_way_story():
    f.set(write_mode="on")
    j_ms, j_g = f.person("Jane Example", "jane@example.com", "(555) 555-0101")
    f.ms_put("AAM-work", {"givenName": "Wes", "surname": "Work", "displayName": "Wes Work",
                          "emailAddresses": [{"address": "wes@work.example"}], "mobilePhone": "(555) 555-0102"})
    f.g_put("people/c-home", {"names": [{"givenName": "Hal", "familyName": "Home"}],
                              "emailAddresses": [{"value": "hal@home.example"}]})
    before_ms = {k: dict(v) for k, v in MS.items()}
    assert sync.start() == 1
    r = f.run()
    # the Microsoft-only contact that existed at the start IS copied (one-way), Google-only is not sent back
    assert r["created"] == 1 and "Wes Work" in g_names(), dict(r)
    assert ms_names() == ["Jane Example", "Wes Work"]
    assert f.run()["created"] == 0

    # Microsoft edit -> Google
    f.edit_ms(j_ms, personalNotes="from work")
    assert f.run()["updated"] == 1 and f.notes_g(j_g) == "from work"
    # Google edit stays in Google and is never sent to Microsoft
    f.edit_g(j_g, phoneNumbers=[{"value": "(555) 555-0199", "type": "mobile"}])
    r = f.run()
    assert MS[j_ms]["mobilePhone"] == "(555) 555-0101" and r["updated"] == 0, dict(r)
    assert f.run()["updated"] == 0, "no repeat"
    # same field changed on both: Microsoft wins, no write to Microsoft
    f.edit_g(j_g, biographies=[{"value": "google note", "contentType": "TEXT_PLAIN"}])
    f.edit_ms(j_ms, personalNotes="work note")
    f.run()
    assert f.notes_g(j_g) == "work note" and MS[j_ms]["personalNotes"] == "work note"

    # new in Google: not copied to Microsoft
    f.g_put("people/c-new", {"names": [{"givenName": "New", "familyName": "Google"}]})
    assert f.run()["created"] == 0 and "New Google" not in str(ms_names())

    # deleted in Google: Microsoft keeps it, the link goes, it isn't copied back
    wes_g = next(rn for rn, p in G.items() if (p.get("names") or [{}])[0].get("givenName") == "Wes")
    G.pop(wes_g)
    r = f.run()
    assert "AAM-work" in MS and r["deleted"] == 0 and "Wes Work" not in g_names(), dict(r)
    assert f.run()["created"] == 0

    # deleted in Microsoft: the Google copy goes (to the recycle bin)
    f.ms_delete(j_ms)
    r = f.run()
    assert r["deleted"] == 1 and j_g not in G

    # the pages can't write to Microsoft either
    for call in (lambda: writer.update([{"side": "microsoft", "id": "AAM-work"}], {"name": "x"}),
                 lambda: writer.create({"name": "x"}, sides=("microsoft",)),
                 lambda: writer.delete([{"side": "microsoft", "id": "AAM-work"}]),
                 lambda: writer.patch_graph("AAM-work", {"categories": []}, "Wes Work")):
        try:
            call()
            raise AssertionError("a page write to Microsoft got through")
        except writer.Refused as e:
            assert "only read" in str(e)
    # nothing in Microsoft was ever changed by the app (only the test's own edits/deletes)
    assert set(MS) <= set(before_ms) and MS["AAM-work"] == before_ms["AAM-work"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
