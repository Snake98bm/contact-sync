"""Contacts and Recycle bin pages (search, filters, sorting, details) and photos in backups.
Run: python tests/test_pages.py"""
import base64
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
import backup  # noqa: E402
import clean  # noqa: E402
import jobs  # noqa: E402
import store  # noqa: E402
import web  # noqa: E402
import writer  # noqa: E402

store.init()
writer.init()


def c(side, cid, given, family, emails=(), phones=(), notes="", groups=(), updated="2026-01-01T00:00:00Z", addr=(),
      company=""):
    return {"side": side, "id": cid, "name": f"{given} {family}".strip() or company, "shown_as": "", "given": given,
            "middle": "", "family": family, "company": company, "title": "", "emails": list(emails),
            "phones": [{"value": p, "type": "mobile"} for p in phones], "addr": list(addr),
            "addresses": [", ".join(v for v in a.values() if v) for a in addr], "birthday": "", "notes": notes,
            "groups": list(groups), "updated": updated}


def report():
    contacts = [
        c("microsoft", "m1", "Anna", "Zed", ["anna@example.com"], ["(555) 555-0101"], "likes tea", ["Cal-Com"],
          "2099-01-01T00:00:00Z", [{"type": "home", "street": "1 Example St", "city": "", "region": "CA", "postal": ""}]),
        c("google", "g1", "Anna", "Zed", ["anna@example.com"], ["(555) 555-0101"], "likes coffee", ["Cal-Com"]),
        c("microsoft", "m2", "Bob", "Young", ["bob@example.com"], [], company="Acme"),
        c("google", "g2", "Bob", "Young", ["bob@example.com"], [], company="Acme"),
        c("google", "g3", "Cara", "Xavier", [], ["(555) 555-0103"]),
    ]
    r = clean.analyse(contacts)
    r.update(created=1, groups=r["groups"])
    return r


def names_in(html):
    import re
    return re.findall(r"href='/contacts/[0-9a-f]{12}'>([^<]+)</a>", html)


def test_contacts_filters_and_sorts():
    r = report()
    assert names_in(web.contacts_page(r)) == ["Anna Zed", "Bob Young", "Cara Xavier"]
    assert names_in(web.contacts_page(r, sort="name_desc")) == ["Cara Xavier", "Bob Young", "Anna Zed"]
    assert names_in(web.contacts_page(r, sort="last")) == ["Cara Xavier", "Bob Young", "Anna Zed"]
    assert names_in(web.contacts_page(r, sort="company"))[0] == "Bob Young"
    assert names_in(web.contacts_page(r, sort="recent"))[0] == "Anna Zed"
    assert names_in(web.contacts_page(r, show="one")) == ["Cara Xavier"]
    assert names_in(web.contacts_page(r, show="both")) == ["Anna Zed", "Bob Young"]
    assert names_in(web.contacts_page(r, show="no_phone")) == ["Bob Young"]
    assert names_in(web.contacts_page(r, show="no_email")) == ["Cara Xavier"]
    assert names_in(web.contacts_page(r, show="no_addr")) == ["Bob Young", "Cara Xavier"]
    assert names_in(web.contacts_page(r, show="addr_gaps")) == ["Anna Zed"]
    assert names_in(web.contacts_page(r, show="notes")) == ["Anna Zed"]
    assert names_in(web.contacts_page(r, show="differ")) == ["Anna Zed"]          # notes differ
    assert names_in(web.contacts_page(r, show="recent")) == ["Anna Zed"]
    assert names_in(web.contacts_page(r, group="Cal-Com")) == ["Anna Zed"]
    assert names_in(web.contacts_page(r, q="acme")) == ["Bob Young"]
    assert "Any label or category" in web.contacts_page(r)


def _bin(name, ts, ms=None, g=None, restored=None, photo=None):
    return {"id": int(ts), "ts": ts, "name": name, "restored": restored, "note": None,
            "ms_raw": json.dumps([ms] if ms else []), "g_raw": json.dumps([g] if g else []),
            "has_photo": bool(photo), "ms_photo": None, "g_photo": photo, "reason": ""}


def bin_names(html):
    import re
    return re.findall(r"href='/bin/\d+'>([^<]+)</a>", html)


def test_bin_search_filter_sort_and_details():
    ms = {"id": "AAM1", "givenName": "Anna", "surname": "Zed", "displayName": "Anna Zed",
          "emailAddresses": [{"address": "anna@example.com"}], "mobilePhone": "(555) 555-0101"}
    g = {"resourceName": "people/c1", "names": [{"givenName": "Anna", "familyName": "Zed"}],
         "emailAddresses": [{"value": "anna@example.com"}], "biographies": [{"value": "a note"}]}
    jpeg = base64.b64encode(b"\xff\xd8\xff\xe0fakejpeg").decode()
    items = [_bin("Anna Zed", 300, ms, g, photo=jpeg), _bin("Bob Young", 200, ms={"id": "AAM2", "displayName": "Bob Young"}),
             _bin("Cara Xavier", 100, g={"resourceName": "people/c3", "names": [{"givenName": "Cara"}]}, restored=150)]
    items[1]["reason"] = "Sync: deleted in Google"
    items[0]["reason"] = "Cleanup: merged into another copy"
    page = lambda **kw: bin_names(web.bin_page(items, write_mode="on", **kw))
    assert page() == ["Anna Zed", "Bob Young", "Cara Xavier"]
    assert page(sort="old") == ["Cara Xavier", "Bob Young", "Anna Zed"]
    assert page(sort="name_desc") == ["Cara Xavier", "Bob Young", "Anna Zed"]
    assert page(show="waiting") == ["Anna Zed", "Bob Young"] and page(show="restored") == ["Cara Xavier"]
    assert page(show="both") == ["Anna Zed"] and page(show="photo") == ["Anna Zed"]
    assert page(show="sync") == ["Bob Young"] and page(show="cleanup") == ["Anna Zed"]
    assert page(q="5550101") == ["Anna Zed"] and page(q="deleted in google") == ["Bob Young"]
    d = web.bin_detail_page(items[0], "on")
    assert "data:image/jpeg;base64," in d and "a note" in d and "Restore to both" in d and "anna@example.com" in d
    assert "Restored" in web.bin_detail_page(items[2], "on")


def test_bin_reasons_from_history():
    writer._version("google", "people/c9", "Dee Example", "delete", before={}, note="sync: deleted in Microsoft 365 recycle bin #7")
    writer._version("microsoft", "AAM9", "Eve Example", "delete", before={}, note="recycle bin #8")
    reasons = writer.bin_reasons()
    assert reasons[7] == "Sync: deleted in Microsoft 365" and reasons[8] == "Deleted from the Contacts page"


def test_linked_copies_are_one_person():
    a = c("microsoft", "m9", "Casey", "Example", company="5555550199")
    b = c("google", "g9", "Casey", "Example", company="5555550199")
    b["name"] = a["name"] = "Casey Example"
    assert clean.analyse([a, b])["counts"]["paired"] == 0          # nothing shared...
    r = clean.analyse([a, b], links=[("m9", "g9")])
    assert r["counts"]["paired"] == 1 and r["counts"]["only_ms"] == 0   # ...but they're linked for sync


def test_phone_number_in_company_field_moves_to_phones():
    import cleanup
    x = c("google", "g9", "Casey", "Example", company="5555550199")
    rec, reasons, _ = cleanup.tidy(x)
    assert rec["company"] == "" and [p["value"] for p in rec["phones"]] == ["+1 (555) 555-0199"], rec
    assert "move phone number out of the company field" in reasons
    y = c("google", "g8", "Real", "Company", company="3M Company")
    assert cleanup.tidy(y)[0]["company"] == "3M Company"                # a real company stays


def test_photos_in_backups():
    import google
    import msgraph
    msgraph.get_photo = lambda cid: b"\xff\xd8ms" if cid == "AAM1" else None
    google.get_photo = lambda raw: b"\xff\xd8g"
    raw_ms = {"contacts": [{"id": "AAM1"}, {"id": "AAM2"}], "folders": []}
    raw_g = {"people": [{"resourceName": "people/c1", "photos": [{"url": "https://lh3.googleusercontent.com/x=s100",
                                                                    "default": False}]},
                        {"resourceName": "people/c2", "photos": [{"url": "https://lh3.googleusercontent.com/y", "default": True}]}],
             "groups": []}
    photos = jobs.Runner()._photos(raw_ms, raw_g)
    assert set(photos["microsoft"]) == {"AAM1"} and set(photos["google"]) == {"people/c1"}
    backup.save(raw_ms, raw_g, [], {}, photos)
    assert base64.b64decode(backup.latest_photo("google", "people/c1")) == b"\xff\xd8g"
    assert backup.latest_photo("microsoft", "AAM2") is None


def test_cleanup_rows_show_the_card():
    c1 = {"side": "microsoft", "id": "m1", "name": "Jane Example", "company": "", "title": "", "phones": ["(555) 555-0100"],
          "emails": ["j@example.com"], "addr": [{"type": "work", "street": "", "city": "Springfeld"}], "birthday": "",
          "groups": [], "notes": "a note"}
    p = {"key": "abcdef012345", "members": [c1, dict(c1, side="google", id="g1", addr=[])], "name": "Jane Example"}
    people = {("microsoft", "m1"): p, ("google", "g1"): p}
    mem = [{"side": "microsoft", "id": "m1", "name": "Jane Example"}]
    i = {"id": 1, "kind": "address", "default": False, "title": "Jane Example", "detail": "x", "members": mem,
         "addr_type": "work", "before": {"city": "Springfeld"}, "after": {"city": "Springfeld"}}
    plan = {"plan_id": 1, "created": 0, "applied": None, "result": None, "counts": {},
            "items": [i, dict(i, id=2, kind="tidy"),
                      dict(i, id=3, kind="shared", kind_of="phone", shown="(555) 555-0100",
                           people=[{"name": "Jane Example", "members": mem}])]}
    st = {"running": False, "building": False, "done": 0, "total": 0, "log": [], "step": ""}
    h = web.cleanup_page(plan, st, "on", people=people)
    # an old plan (no person key): address and tidy are each a card of their own, plus the shared card
    assert h.count("Show card") == 3 and h.count("/contacts/abcdef012345") == 3, h.count("Show card")
    assert "Address (Work)" in h and "Springfeld" in h and "a note" in h
    # each card: make the changes / leave it / delete the contact; each address: fix / remove / leave
    assert "name='fix_1_do' value='delete_contact'" in h and "name='fix_2_do' value='leave'" in h
    assert "name='addr_1_do' value='remove'" in h and "name='fix_3_do'" not in h


def test_cleanup_one_card_per_person_with_exact_changes():
    mem = lambda s, i: [{"side": s, "id": i, "name": "Jane Example"}]
    tidy = {"kind": "tidy", "default": True, "title": "Jane Example", "detail": "phone format", "pkey": "abc"}
    plan = {"plan_id": 7, "created": 0, "applied": None, "result": None, "counts": {}, "items": [
        dict(tidy, id=1, members=mem("google", "g1"), changes=[
            {"field": "Name", "before": "Example, Jane", "after": "Jane Example"},
            {"field": "Phone", "before": "5595550142", "after": "+1 (559) 555-0142"}]),
        dict(tidy, id=2, members=mem("microsoft", "m1"), changes=[
            {"field": "Phone", "before": "5595550142", "after": "+1 (559) 555-0142"}]),
        {"id": 3, "kind": "address", "default": False, "title": "Jane Example", "detail": "looked up ZIP",
         "pkey": "abc", "members": mem("microsoft", "m1") + mem("google", "g1"), "addr_type": "home",
         "before": {"street": "1 main st"}, "after": {"street": "1 Main St", "postal": "93721"}},
        {"id": 4, "kind": "combine", "default": True, "title": "Ann Demo", "detail": "x",
         "members": mem("microsoft", "m2") + mem("google", "g2") + mem("google", "g3"),
         "result": {"sides": ["microsoft", "google"], "phones": [{"value": "+1 (559) 555-0190", "type": "work",
                                                                   "new_to": ["microsoft"]}],
                    "emails": [], "addr": [], "extra": {"google": 1}}},
        {"id": 5, "kind": "copy", "default": True, "title": "Carl", "detail": "Only in Google → copy",
         "members": mem("google", "g4"), "makes": ["carl@example.com"]}]}
    st = {"running": False, "building": False, "done": 0, "total": 0, "log": [], "step": ""}
    h = web.cleanup_page(plan, st, "on")
    assert h.count("class='card pad fixcard") == 1, "Jane should be one card, not one per account"
    assert h.count("5595550142") == 1 and "+1 (559) 555-0142" in h          # same change on both: one line
    assert "Example, Jane" in h and "1 main st" in h and "1 Main St, 93721" in h
    assert "name='fix' value='1'" in h and "Make these 3 changes" in h and "Check this" in h
    assert "value='keep' id='a3keep' checked" in h                         # an unsure address starts as "leave"
    assert "new to M365" in h and "1 extra Google copy" in h and "With: carl@example.com" in h
    assert "Fix it" not in h


def test_phone_rows_on_the_edit_page():
    rec = {"given": "Jane", "family": "Example", "phones": [{"value": "(555) 555-0100", "type": "mobile"},
                                                            {"value": "(555) 555-0101", "type": "main"}]}
    p = {"key": "abcdef012345", "members": [{"side": "google", "id": "g1"}], "name": "Jane Example"}
    h = web.contact_edit_page(p, rec, write_mode="on")
    assert 'name="phone_0_num" value="(555) 555-0100"' in h and 'name="phone_2_num" value=""' in h, h[:200]
    assert '<option value="custom" selected>' in h and 'value="main"' in h and "Add a phone" in h
    form = {"given": "Jane", "family": "Example", "phone_0_num": "(555) 555-0100", "phone_0_type": "home",
            "phone_1_num": "(555) 555-0101", "phone_1_type": "custom", "phone_1_custom": "Main",
            "phone_2_num": "", "phone_2_type": "mobile", "phone_3_num": "(555) 555-0102", "phone_3_type": "work"}
    got = web.parse_edit_form(form.get)["phones"]
    assert got == [{"value": "(555) 555-0100", "type": "home"}, {"value": "(555) 555-0101", "type": "main"},
                   {"value": "(555) 555-0102", "type": "work"}], got
    assert web.parse_edit_form({"given": "J", "phones": "(555) 555-0100 | home"}.get)["phones"][0]["type"] == "home"


def test_favicon_is_a_real_ico_and_pages_link_it():
    import icon
    data, ctype = icon.get("favicon.ico")
    assert ctype == "image/x-icon" and data[:4] == b"\x00\x00\x01\x00" and data[4] == 3, data[:8]
    h = web.page("x", "/", "")
    assert '/favicon.ico?v=' in h and '/favicon.svg?v=' in h and '/apple-touch-icon.png?v=' in h


def test_show_card_marks_what_goes_in_red_and_what_comes_in_green():
    # Dec 21: Karl Richards' Google copy had one P.O. Box twice; the card must show which line goes
    box = {"street": "P.O. Box 3945", "city": "Visalia", "region": "CA", "postal": "93278", "type": "work"}
    g = {"side": "google", "id": "people/k", "name": "Karl Richards", "phones": [{"value": "5597328662", "type": "work"}],
         "emails": [], "addr": [box, dict(box)], "groups": [], "notes": ""}
    people = {("google", "people/k"): {"key": "pk", "members": [g]}}
    item = {"members": [{"side": "google", "id": "people/k"}]}
    marks = {"google": [{"field": "Address", "before": "P.O. Box 3945, Visalia, CA, 93278",
                         "after": "removed (the same address is listed twice)"},
                        {"field": "Phone", "before": "5597328662", "after": "+1 (559) 732-8662"}]}
    out = web._card(item, people, marks)
    assert out.count("<s>P.O. Box 3945") == 1, out             # only one of the two copies is marked
    assert "fdecec" in out and "e8f6ec" in out and "+1 (559) 732-8662" in out, out
    assert "goes" in out                                         # the legend
    assert "fdecec" not in web._card(item, people)              # no changes, no marks


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
