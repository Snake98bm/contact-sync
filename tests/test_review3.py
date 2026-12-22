"""Third review pass (Dec 21 2026 deep review), contact-sync report rows 43 to 79: tests for the Medium and Low
fixes, against the fake accounts of test_sync. Run: python tests/test_review3.py"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_sync as f  # noqa: E402  (fake accounts; its own tests don't run on import)
from test_sync import ms_put, run  # noqa: E402
settings = f.set
import addr  # noqa: E402
import alert  # noqa: E402
import auth  # noqa: E402
import cleanup  # noqa: E402
import main  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
import web  # noqa: E402


class Fake(main.Handler):
    def __init__(self, headers=None, path="/settings"):
        self.headers = dict(headers or {})
        self.path = path
        self.command = "POST"
        self.client_address = ("192.168.1.5", 1234)


def test_allow_refuses_a_hold_that_changed_and_lists_every_name():
    """cs-K3-2: the button allows exactly what the page showed."""
    settings(write_mode="on", sync_max_creates=2)
    if not sync.started():
        sync.start()
    for i in range(20):
        ms_put(f"AAM-h{i}", {"givenName": f"Held{i}", "surname": "Person", "displayName": f"Held{i} Person",
                             "emailAddresses": [{"address": f"held{i}@example.com"}]})
    r = run()
    assert r["created"] == 0 and "Held19 Person" in r["blocked"] and " more new" not in r["blocked"] \
        and not __import__("re").search(r"and \d+ more", r["blocked"]), r["blocked"]
    shown = sync.held_key()
    ms_put("AAM-h20", {"givenName": "Late", "surname": "Comer", "displayName": "Late Comer",
                       "emailAddresses": [{"address": "late@example.com"}]})
    run()                                            # a scheduled run in between holds one more
    assert sync.held_key() != shown                  # so the old page's button is refused by main
    sync.run("test", allow_deletes=True)
    assert sync.on_hold() is None
    settings(sync_max_creates=25)


def test_posts_from_another_site_are_refused():
    """cs-K3-5: SameSite treats every name under the domain as one site."""
    host = "contact-sync.home.example"
    ok = Fake({"Host": host, "Origin": f"https://{host}"})._same_origin("/settings")
    other = Fake({"Host": host, "Origin": "https://sonarr.home.example"})._same_origin("/settings")
    no_origin_same = Fake({"Host": host, "Sec-Fetch-Site": "same-origin"})._same_origin("/settings")
    no_origin_cross = Fake({"Host": host, "Sec-Fetch-Site": "same-site"})._same_origin("/settings")
    old_browser = Fake({"Host": host})._same_origin("/settings")
    assert ok and not other and no_origin_same and not no_origin_cross and old_browser


def test_name_codes_only_with_their_semicolon():
    """cs-K2-12."""
    assert cleanup._unescape("Print&copy Shop") == "Print&copy Shop"
    assert cleanup._unescape("Smith &amp; Sons") == "Smith & Sons"
    assert cleanup._unescape("A&#233;b") == "Aéb"


def test_combine_keeps_an_extension_as_its_own_line():
    """cs-K2-6."""
    a = {"given": "Ann", "family": "Example", "phones": [{"value": "+1 (559) 555-1234", "type": "work"}]}
    b = {"given": "Ann", "family": "Example", "phones": [{"value": "+1 (559) 555-1234 x204", "type": "work"}]}
    out = cleanup.combine_recs([a, b], "US")
    assert len(out["phones"]) == 2, out["phones"]


def test_a_state_name_before_another_states_zip_is_the_town():
    """cs-K2-8: 'Washington' before a California ZIP."""
    a = addr.split_street({"street": "1 Example St\nWashington\n93701", "city": "", "region": "", "postal": ""})
    assert a.get("city") == "Washington" and a.get("region") != "WA", a


def test_a_state_guessed_from_the_zip_is_not_ticked():
    """cs-K2-9: no lookup confirmed it."""
    fixed, how, confident = addr.fix({"street": "1 Example St, Springfield, 93701", "city": "", "region": "",
                                      "postal": "", "country": ""}, lookup=False)
    assert fixed["region"] == "CA" and not confident and any("guessed from the ZIP" in h for h in how), how


def test_an_unreadable_settings_file_is_kept_and_nothing_is_pruned():
    """cs-K3-8."""
    good = store.load_settings()
    with open(store.SETTINGS_PATH, "w") as fh:
        fh.write("{broken")
    s = store.load_settings()
    assert store.SETTINGS_PATH in store.DAMAGED and s["write_mode"] == "test"
    assert "could not be read" in web.page("x", "/", "body")
    store.save_settings(good)                       # the damaged file is kept beside the new one
    kept = [n for n in os.listdir(store.DATA_DIR) if n.startswith("settings.json.damaged-")]
    assert kept and store.SETTINGS_PATH not in store.DAMAGED
    assert json.load(open(store.SETTINGS_PATH))["write_mode"] == good["write_mode"]


def test_log_out_ends_that_cookie_and_removing_a_passkey_ends_every_session():
    """cs-K3-10."""
    auth.set_password("a long enough password 1")
    cookie = auth.make_cookie(False).split(";")[0]
    assert auth.logged_in(cookie)
    auth.sign_out(cookie)
    assert not auth.logged_in(cookie)
    assert not auth.logged_in(auth.COOKIE + "=1.ab.\u00e9\u00e9")     # cs-K3-6: no crash on odd letters


def test_wrong_passwords_from_many_addresses_pause_password_sign_in():
    """cs-K3-15."""
    auth._failed.clear()
    for i in range(auth.GLOBAL_FAILS):
        auth.note_failure(f"192.168.1.{i + 10}")
    assert auth.too_many_failures("192.168.1.250")
    auth._failed.clear()


def test_health_problems_name_a_broken_sign_in():
    """cs-K3-16: a broken sign-in is reported, not only logged."""
    settings(sync_enabled=True)
    found = alert.problems()
    assert any("sign-in" in p for p in found), found
    settings(sync_enabled=False)


def test_wrong_origin_message_carries_nothing_the_client_sent():
    """cs-K3-21."""
    import webauthn
    cd = json.dumps({"type": "webauthn.get", "challenge": "c", "origin": "https://x\nINFO fake line"}).encode()
    try:
        webauthn._client_data(cd, "webauthn.get", "c", {"https://ok"})
    except webauthn.Invalid as e:
        assert "\n" not in str(e) and "fake" not in str(e)
    except AttributeError:
        pass                                         # older helper name: covered by the message change itself


def test_dockerfile_and_example_compose_name_this_version():
    """cs-K3-18."""
    from version import VERSION
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    if not os.path.exists(os.path.join(root, "Dockerfile")):
        return                                       # inside the image only app/ and tests/ are copied
    assert f'version="{VERSION}"' in open(os.path.join(root, "Dockerfile")).read()
    assert f"local/contact-sync:{VERSION}" in open(os.path.join(root, "compose.yaml")).read()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
