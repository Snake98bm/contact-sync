"""Second-pass code review (Dec 14 2026), contact-sync report rows 15 to 42: one test per fixed finding,
against the fake accounts of test_sync. Run: python tests/test_review2.py"""
import base64
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_sync as f  # noqa: E402  (fake accounts; its own tests don't run on import)
from test_sync import MS, G, ms_put, g_put, edit_ms, edit_g, run  # noqa: E402
settings = f.set
import backup  # noqa: E402
import clean  # noqa: E402
import google  # noqa: E402
import model  # noqa: E402
import net  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
import writer  # noqa: E402


def ms_emails(cid):
    return [e["address"] for e in MS[cid].get("emailAddresses") or []]


def g_emails(rn):
    return [e["value"] for e in G[rn].get("emailAddresses") or []]


def pair(ms_id, rn, ms_body, g_body):
    """Two copies of one person, linked by the next run."""
    ms_put(ms_id, ms_body)
    g_put(rn, g_body)
    r = run()
    assert r["linked_new"] >= 1, dict(r)
    return ms_id, rn


def test_row15_a_database_that_was_never_started_changes_nothing():
    settings(write_mode="on", sync_enabled=True)
    ms_put("AAM-r15", {"givenName": "Solo", "surname": "Outlook", "displayName": "Solo Outlook",
                       "emailAddresses": [{"address": "solo@example.com"}]})
    writer.create(dict(writer.TEST_REC))          # a write before the start leaves seen rows behind
    sync.run("test")
    r = f.last_run()
    assert "never started" in (r["error"] or "") and r["created"] == 0, dict(r)
    assert not sync.status()["started"]
    assert sync.start() >= 0                      # the start is still possible
    assert sync.status()["started"]
    assert run()["created"] == 0                  # one-sided contacts of the start are left alone


def test_row15_many_new_contacts_at_once_wait_until_allowed_by_name():
    settings(sync_max_creates=2)
    for i in range(3):
        ms_put(f"AAM-new{i}", {"givenName": f"New{i}", "surname": "Person", "displayName": f"New{i} Person",
                               "emailAddresses": [{"address": f"new{i}@example.com"}]})
    r = run()
    assert r["created"] == 0 and "New0 Person" in (r["blocked"] or ""), dict(r)
    # the Dashboard says so, with a link to the Sync page (Dec 21: a hold sat unseen for 5 days)
    import web
    hold = sync.on_hold()
    assert hold and hold["creates"] == 3 and hold["since"], hold
    html = web.dashboard({"state": "ok"}, {"state": "ok"}, {"running": False, "step": ""}, None, None, "-", False,
                         hold=hold)
    assert "Sync is on hold" in html and "3 new contacts" in html and 'href="/sync"' in html, html
    sync.run("test", allow_deletes=True)
    r = f.last_run()
    assert r["created"] == 3 and not r["blocked"], dict(r)
    assert sync.on_hold() is None
    settings(sync_max_creates=25)


def test_row16_outlook_only_emails_are_not_pushed_out():
    ms, g = pair("AAM-r16", "people/c-r16",
                 {"givenName": "Olga", "surname": "Slots", "displayName": "Olga Slots",
                  "emailAddresses": [{"address": "olga@example.com"}, {"address": "own1@example.com"},
                                     {"address": "own2@example.com"}]},
                 {"names": [{"givenName": "Olga", "familyName": "Slots"}],
                  "emailAddresses": [{"value": "olga@example.com"}]})
    edit_g(g, emailAddresses=[{"value": "olga@example.com"}, {"value": "b@example.com"}, {"value": "c@example.com"}])
    run()
    assert {"own1@example.com", "own2@example.com"} <= set(ms_emails(ms)), ms_emails(ms)
    assert "olga@example.com" in ms_emails(ms)
    assert {"b@example.com", "c@example.com"} <= set(g_emails(g))          # Google still has its new ones


def test_row17_an_address_kind_the_sender_did_not_touch_stays():
    where = lambda s: {"street": s, "city": "Springfield", "state": "CA", "postalCode": "90000",
                       "countryOrRegion": "United States"}
    gw = lambda k, s: {"type": k, "streetAddress": s, "city": "Springfield", "region": "CA", "postalCode": "90000",
                       "country": "United States"}
    ms, g = pair("AAM-r17", "people/c-r17",
                 {"givenName": "Hal", "surname": "Homes", "displayName": "Hal Homes",
                  "emailAddresses": [{"address": "hal@example.com"}],
                  "homeAddress": where("5 Elm St"), "businessAddress": where("1 Main St")},
                 {"names": [{"givenName": "Hal", "familyName": "Homes"}], "emailAddresses": [{"value": "hal@example.com"}],
                  "addresses": [gw("home", "7 Oak Ave"), gw("work", "1 Main St")]})
    edit_g(g, addresses=[gw("home", "7 Oak Ave"), gw("work", "2 Main St")])
    run()
    assert MS[ms]["homeAddress"]["street"] == "5 Elm St", MS[ms]["homeAddress"]
    assert MS[ms]["businessAddress"]["street"] == "2 Main St"


def test_row18_19_googles_second_address_line_reaches_outlook():
    a = model.from_people({"resourceName": "people/x", "addresses": [
        {"type": "home", "streetAddress": "5 Elm St", "extendedAddress": "Apt 4", "city": "Springfield"}]}, {})
    assert a["addr"][0]["street"] == "5 Elm St\nApt 4"
    body = model.to_people({"addr": [{"type": "home", "street": "5 Elm St\nApt 4", "city": "Springfield"}]},
                           {"addresses": [{"type": "home", "streetAddress": "5 Elm St", "extendedAddress": "Apt 4"}]})
    assert body["addresses"][0]["streetAddress"] == "5 Elm St\nApt 4" and "extendedAddress" not in body["addresses"][0]
    # another address of that kind took its place: the old one's apartment line and PO box don't stay
    body = model.to_people({"addr": [{"type": "home", "street": "9 New Rd", "city": "Elsewhere"}]},
                           {"addresses": [{"type": "home", "streetAddress": "5 Elm St", "extendedAddress": "Apt 4",
                                           "poBox": "12", "countryCode": "US"}]})
    assert not {"extendedAddress", "poBox", "countryCode"} & set(body["addresses"][0]), body


def test_row20_a_chosen_display_name_is_kept():
    base = {"id": "AAM1", "givenName": "Jane", "surname": "Example", "displayName": "Mom"}
    rec = model.editable(model.from_graph(base))
    assert "displayName" not in model.to_graph(dict(rec, notes="x"), base)[0]
    assert model.to_graph(dict(rec, given="Janet"), base)[0]["displayName"] == "Janet Example"
    base = {"id": "AAM2", "displayName": "Front Desk", "companyName": "Example Co"}
    rec = model.editable(model.from_graph(base))
    assert "displayName" not in model.to_graph(dict(rec, notes="x"), base)[0]


def test_row21_a_delete_whose_answer_was_lost_keeps_its_recycle_bin_row():
    ids, _ = writer.create(dict(writer.TEST_REC, given="Contact-Sync Test", family="Lost Answer"), sides=("google",))
    before = len(writer.bin_items())
    real = google.delete_person

    def gone_but_failed(rn):
        G.pop(rn)
        raise net.HttpError(503, "timeout", rn)
    google.delete_person = gone_but_failed
    try:
        try:
            writer.delete([{"side": "google", "id": ids["google"]}])
        except writer.Refused:
            pass
    finally:
        google.delete_person = real
    assert len(writer.bin_items()) == before + 1          # the only copy is in the bin
    # and a delete answered "not found" (an earlier try went through) counts as done
    ids, _ = writer.create(dict(writer.TEST_REC, given="Contact-Sync Test", family="Not Found"), sides=("google",))

    def already_gone(rn):
        G.pop(rn)
        raise net.HttpError(404, "not found", rn)
    google.delete_person = already_gone
    try:
        writer.delete([{"side": "google", "id": ids["google"]}])
    finally:
        google.delete_person = real


def test_row22_an_edit_made_while_the_run_works_is_not_overwritten():
    ms, g = pair("AAM-r22", "people/c-r22",
                 {"givenName": "Ed", "surname": "Racer", "displayName": "Ed Racer",
                  "emailAddresses": [{"address": "ed@example.com"}]},
                 {"names": [{"givenName": "Ed", "familyName": "Racer"}], "emailAddresses": [{"value": "ed@example.com"}]})
    edit_ms(ms, jobTitle="Chief")
    real = google.fetch_all

    def list_then_edit():
        out = real()
        edit_g(g, biographies=[{"value": "typed in Google meanwhile", "contentType": "TEXT_PLAIN"}])
        return out
    google.fetch_all = list_then_edit
    try:
        r = run()
    finally:
        google.fetch_all = real
    assert r["skipped"] >= 1, dict(r)
    run()
    assert f.notes_g(g) == "typed in Google meanwhile" and MS[ms]["personalNotes"] == "typed in Google meanwhile"
    assert G[g]["organizations"][0]["title"] == "Chief"


def test_row24_a_shared_number_and_first_name_is_not_one_person():
    assert not clean.same_person_name({"name": "Ann Smith"}, {"name": "Ann Jones"})
    assert clean.same_person_name({"name": "Dr. Ann Q Smith"}, {"name": "ann smith"})
    assert clean.same_person_name({"name": "Иван Петров"}, {"name": "иван петров"})
    assert not clean.same_person_name({"name": "Иван Петров"}, {"name": "Олег Петров"})
    ms_put("AAM-ann", {"givenName": "Ann", "surname": "Smith", "displayName": "Ann Smith",
                       "businessPhones": ["(555) 555-0777"]})
    g_put("people/c-ann", {"names": [{"givenName": "Ann", "familyName": "Jones"}],
                           "phoneNumbers": [{"value": "(555) 555-0777", "type": "work"}]})
    r = run()
    assert r["linked_new"] == 0 and r["created"] == 0 and "Cleanup" in r["log"], dict(r)
    assert not store.q("SELECT 1 FROM links WHERE ms_id='AAM-ann' OR g_id='people/c-ann'")
    assert run()["created"] == 0                  # and it stays that way


def test_row25_a_seen_contact_moved_to_another_folder_is_not_copied():
    ms_put("AAM-r25", {"givenName": "Mo", "surname": "Ving", "displayName": "Mo Ving",
                       "emailAddresses": [{"address": "mo@example.com"}]})
    store.x("INSERT INTO seen(side, id, ts) VALUES('microsoft', 'AAM-r25', 0)")   # left alone by the start
    assert run()["created"] == 0
    MS["AAM-r25b"] = dict(MS.pop("AAM-r25"), id="AAM-r25b", parentFolderId="folder2")
    r = run()
    assert r["created"] == 0, dict(r)
    assert store.q("SELECT 1 FROM seen WHERE side='microsoft' AND id='AAM-r25b'")


def test_row26_a_second_mobile_keeps_its_google_type():
    body = model.to_people({"phones": [{"value": "(555) 555-0101", "type": "mobile"},
                                       {"value": "(555) 555-0102", "type": "work"}]},
                           {"phoneNumbers": [{"value": "(555) 555-0101", "type": "mobile"},
                                             {"value": "(555) 555-0102", "type": "mobile"}]})
    assert [p["type"] for p in body["phoneNumbers"]] == ["mobile", "mobile"]


def test_row27_held_deletes_are_named_and_only_those_are_allowed():
    settings(sync_max_deletes=1)
    made = [f.person(f"Del{i} Named", f"del{i}@example.com", f"(555) 555-03{i:02d}") for i in range(2)]
    assert run()["linked_new"] == 2
    for ms, _ in made:
        f.ms_delete(ms)
    r = run()
    assert r["deleted"] == 0 and "Del0 Named" in r["blocked"] and "Del1 Named" in r["blocked"], dict(r)
    sync.run("test", allow_deletes=True)
    r = f.last_run()
    assert r["deleted"] == 2 and not r["blocked"], dict(r)
    settings(sync_max_deletes=10)


def test_row28_a_restore_brings_back_what_every_saved_copy_held():
    a = {"id": "AAM-c1", "givenName": "Two", "surname": "Copies", "emailAddresses": [{"address": "one@example.com"}]}
    b = {"id": "AAM-c2", "givenName": "Two", "surname": "Copies", "emailAddresses": [{"address": "two@example.com"}],
         "jobTitle": "Boss"}
    bid = writer.bin_only("Two Copies", [a, b], [])
    ids, warns = writer.restore_bin(bid)
    assert set(ms_emails(ids["microsoft"])) == {"one@example.com", "two@example.com"}, warns
    assert MS[ids["microsoft"]]["jobTitle"] == "Boss"


def test_row31_one_way_restores_google_only():
    net.READ_ONLY_SIDES.add("microsoft")
    try:
        bid = writer.bin_only("One Way", [{"id": "AAM-ow", "givenName": "One", "surname": "Way"}],
                              [{"resourceName": "people/c-ow", "names": [{"givenName": "One", "familyName": "Way"}]}])
        ids, warns = writer.restore_bin(bid)
        assert ids.get("google") and not ids.get("microsoft") and any("only read" in w for w in warns), (ids, warns)
    finally:
        net.READ_ONLY_SIDES.discard("microsoft")


def test_row32_deleted_in_both_accounts_goes_to_the_recycle_bin():
    ms, g = f.person("Both Gone", "bothgone@example.com", "(555) 555-0444")
    assert run()["linked_new"] == 1
    before = len(writer.bin_items())
    f.ms_delete(ms)
    G.pop(g)
    r = run()
    assert len(writer.bin_items()) == before + 1 and "deleted in both" in r["log"], dict(r)


def test_row33_a_copy_whose_read_back_fails_is_still_linked():
    ms_put("AAM-r33", {"givenName": "Read", "surname": "Fails", "displayName": "Read Fails",
                       "emailAddresses": [{"address": "readfails@example.com"}]})
    real = writer._fresh

    def failing(m):
        if m["side"] == "google":
            raise net.HttpError(503, "busy", m["id"])
        return real(m)
    writer._fresh = failing
    try:
        r = run()
    finally:
        writer._fresh = real
    assert r["created"] == 1, dict(r)
    assert store.q("SELECT 1 FROM links WHERE ms_id='AAM-r33'")


def test_row34_a_database_error_never_leaves_the_sync_looking_busy():
    real = store.x

    def broken(sql, args=()):
        if sql.startswith("INSERT INTO sync_runs"):
            raise OSError("disk full")
        return real(sql, args)
    store.x = broken
    try:
        try:
            sync.run("test")
        except OSError:
            pass
    finally:
        store.x = real
    assert not sync.state["running"] and not writer.busy["sync"] and not sync._lock.locked()


def test_row35_a_cut_off_photos_file_falls_back_to_an_older_backup():
    older = os.path.join(store.BACKUP_DIR, "2026-01-01_000000")
    newer = os.path.join(store.BACKUP_DIR, "2026-01-02_000000")
    for d in (older, newer):
        os.makedirs(d, exist_ok=True)
    with gzip.open(os.path.join(older, "photos.json.gz"), "wt") as fh:
        json.dump({"google": {"people/c-pic": base64.b64encode(b"pic").decode()}}, fh)
    with open(os.path.join(newer, "photos.json.gz"), "wb") as fh:
        fh.write(gzip.compress(b'{"google": {"people/c-pic": "x')[:20])          # cut off
    backup.drop_cache()
    assert backup.latest_photo("google", "people/c-pic") == base64.b64encode(b"pic").decode()
    backup.drop_cache()
    assert not backup._photo_cache


def test_row39_the_vcf_keeps_middle_names_and_address_parts():
    c = model.from_graph({"id": "AAM-v", "givenName": "Ann", "middleName": "Q", "surname": "Example",
                          "homeAddress": {"street": "5 Elm St", "city": "Springfield", "state": "CA",
                                          "postalCode": "90000"}})
    v = backup.vcard(c)
    assert "N:Example;Ann;Q;;" in v and "ADR;TYPE=HOME:;;5 Elm St;Springfield;CA;90000;" in v, v


def test_row40_an_outlook_birthday_east_of_greenwich_keeps_its_date():
    assert model.from_graph({"id": "x", "birthday": "1990-04-30T22:00:00Z"})["birthday"] == "1990-05-01"
    assert model.from_graph({"id": "x", "birthday": "1990-05-01T11:59:00Z"})["birthday"] == "1990-05-01"
    assert model.from_graph({"id": "x", "birthday": "1990-05-01T07:00:00Z"})["birthday"] == "1990-05-01"


def test_row41_an_edit_before_a_page_write_is_still_copied():
    ms, g = f.person("Page Write", "pagewrite@example.com", "(555) 555-0555")
    assert run()["linked_new"] == 1
    edit_ms(ms, personalNotes="typed in Outlook")            # the owner's edit, not synced yet
    rec = sync.rec_of("microsoft", MS[ms])
    writer.update([{"side": "microsoft", "id": ms}], dict(rec, title="Fixed by Cleanup"), action="cleanup")
    run()
    assert f.notes_g(g) == "typed in Outlook", f.notes_g(g)


def test_row23_another_account_signed_in_changes_nothing():
    t = store.load_tokens()
    store.save_token("google", {**(t.get("google") or {}), "refresh_token": "r", "person": "people/me1",
                                "account": "me@example.com"})
    run()                                         # the first run remembers who is signed in
    store.save_token("google", {**store.load_tokens()["google"], "person": "people/other", "account": "x@example.com"})
    sync.run("test")
    r = f.last_run()
    assert "not the one the sync links were made with" in (r["error"] or ""), dict(r)
    store.save_token("google", {**store.load_tokens()["google"], "person": "people/me1", "account": "me@example.com"})
    run()


def test_hold_alert_goes_to_ntfy_once_a_day_and_stops_when_cleared():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import alert
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((dict(self.headers), self.rfile.read(int(self.headers["Content-Length"])).decode()))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    alert.NTFY_URL, alert.APP_URL = f"http://127.0.0.1:{srv.server_port}/topic", "https://cs.example"
    try:
        settings(sync_max_creates=1)
        for i in range(2):
            ms_put(f"AAM-alert{i}", {"givenName": f"Alert{i}", "surname": "Person", "displayName": f"Alert{i} Person",
                                     "emailAddresses": [{"address": f"alert{i}@example.com"}]})
        run()
        alert.after_run()
        assert len(got) == 1, got
        hdrs, body = got[0]
        assert "on hold" in hdrs["Title"] and hdrs["Click"] == "https://cs.example/sync", hdrs
        assert "2 new contacts waiting" in body and "Alert0" not in body, body     # counts only, no names
        alert.after_run()                          # same hold, same day: no repeat
        assert len(got) == 1
        alert.after_run(now=sync.meta("hold_alerted") + alert.REPEAT + 1)
        assert len(got) == 2                       # a day later: reminded
        sync.run("test", allow_deletes=True)
        alert.after_run()
        assert sync.meta("hold_alerted") is None and len(got) == 2
        assert alert.send("t", "x") is None and len(got) == 3      # the Sync page's test button
    finally:
        alert.NTFY_URL = alert.APP_URL = ""
        settings(sync_max_creates=25)
        srv.shutdown()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
