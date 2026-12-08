"""Which Google / Microsoft account is linked: shown on the dashboard, and a sign-in with a different
Google account is refused. Run: python tests/test_account.py"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["GOOGLE_CLIENT_ID"] = "cid"
os.environ["GOOGLE_CLIENT_SECRET"] = "sec"
import google  # noqa: E402
import msgraph  # noqa: E402
import net  # noqa: E402
import store  # noqa: E402
import web  # noqa: E402

store.init()
# token -> (people/me answer, userinfo answer or None when the email permission is missing)
ACCOUNTS = {
    "old-tok": ({"resourceName": "people/111"}, None),                      # pre-0.14.4 sign-in
    "same-tok": ({"resourceName": "people/111"}, {"sub": "111", "email": "linked@example.com"}),
    "other-tok": ({"resourceName": "people/222"}, {"sub": "222", "email": "other@example.com"}),
}
NEXT = {"tok": None}


def fake_request(method, url, *, form=None, body=None, headers=None, **kw):
    net.check_allowed(method, url)
    if url == google.TOKEN_URL:
        return {"access_token": NEXT["tok"], "refresh_token": "r-" + NEXT["tok"], "expires_in": 3600,
                "scope": f"{google.SCOPE} {google.EMAIL_SCOPE}"}
    tok = headers["Authorization"].split()[1]
    me, info = ACCOUNTS[tok]
    if url.startswith(google.PEOPLE + "/people/me"):
        return me
    if url == google.USERINFO:
        if info is None:
            raise net.HttpError(401, "insufficient scope", url)
        return info
    raise AssertionError(url)


net.request = fake_request


def sign_in(tok):
    url = google.start_login()
    state = url.split("state=")[1].split("&")[0]
    NEXT["tok"] = tok
    return google.finish_login(f"http://localhost/?state={state}&code=4/x")


def link_old():
    store.save_token("google", {"access_token": "old-tok", "refresh_token": "r-old", "expires": time.time() + 999,
                                "account": None, "signed_in": 1})


def test_login_asks_email():
    assert "userinfo.email" in google.start_login()


def test_old_signin_has_note():
    link_old()
    st = google.status()
    assert st["state"] == "ok" and st["account"] is None and "Sign in again" in st["note"]
    html = web._account_card("Google Contacts", st, "/signin/google", "")
    assert "Account email not known" in html


def test_different_account_refused():
    link_old()
    err = sign_in("other-tok")
    assert "different Google account" in err and "other@example.com" in err
    t = store.load_tokens()["google"]
    assert t["access_token"] == "old-tok" and t["refresh_token"] == "r-old"


def test_same_account_shows_email():
    link_old()
    assert sign_in("same-tok") == ""
    t = store.load_tokens()["google"]
    assert t["account"] == "linked@example.com" and t["person"] == "people/111"
    st = google.status()
    assert st["account"] == "linked@example.com" and "note" not in st
    html = web._account_card("Google Contacts", st, "/signin/google", "")
    assert "Account: <b" in html and "linked@example.com" in html
    google._save({"access_token": "same-tok", "expires_in": 3600})     # a token refresh keeps both
    t = store.load_tokens()["google"]
    assert t["account"] == "linked@example.com" and t["person"] == "people/111"


def test_switch_after_forget():
    link_old()
    store.save_token("google", None)        # Settings > Forget Google sign-in
    assert sign_in("other-tok") == ""
    assert store.load_tokens()["google"]["account"] == "other@example.com"


def test_microsoft_note():
    store.save_token("microsoft", {"access_token": "a", "refresh_token": "r", "expires": 0, "account": None})
    msgraph.MAIN.client_id = "x"
    st = msgraph.status()
    assert st["state"] == "ok" and st["account"] is None and st["note"]
    store.save_token("microsoft", {"access_token": "a", "refresh_token": "r", "expires": 0,
                                   "account": "me@contoso.example"})
    st = msgraph.status()
    assert "note" not in st
    if True:
        assert "me@contoso.example" in web._account_card("Microsoft 365", st, "/signin/microsoft", "")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
