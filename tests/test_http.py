"""The request handler, without a network: where a sign-in may send you, pages that stay safe whatever text
they carry, and request bodies that are read whole or refused. Run: python tests/test_http.py"""
import html.parser
import io
import json
import os
import sys
import tempfile
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
os.environ["DATA_DIR"] = tempfile.mkdtemp()
import cleanup  # noqa: E402
import main  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
import web  # noqa: E402
import writer  # noqa: E402

store.init()
writer.init()
sync.init()
cleanup.init()


class Fake(main.Handler):
    """A handler with no socket: it keeps what would have been sent."""
    def __init__(self, headers=None, body=b"", signed_in=True):
        self.headers = dict(headers or {})
        self.rfile = io.BytesIO(body)
        self.command = "POST"
        self.close_connection = False
        self.sent = []
        self._in = signed_in

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        self.sent.append((code, body, headers or {}))

    def _signed_in(self):
        return self._in


class _Tags(html.parser.HTMLParser):
    """Every start tag with its attributes, as a browser reads them (character codes decoded)."""
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def tags(page):
    p = _Tags()
    p.feed(page)
    return p.tags


def test_sign_in_link_cannot_run_script():
    """0.14.2 put the link's `next` value into the page's script as it came: "</script><script>..." ran."""
    evil = "/</script><script>alert(1)</script>"
    page = web.login_page(evil, has_password=True)
    assert "</script><script>alert(1)" not in page
    literal = page[page.index("const nxt=") + len("const nxt="):].split(";\n")[0]
    assert json.loads(literal) == evil                       # still the same text for the script, only spelled safely
    assert web.js_str("a<b>&c") == '"a\\u003cb\\u003e\\u0026c"'
    # ... and such a value doesn't get that far: only a plain path on this site is accepted
    ok = main.Handler._safe_next
    for good in ("/", "/contacts", "/contacts/0123456789ab/edit", "/backups/2026-11-30_023000/contacts.json"):
        assert ok(good) == good, good
    for bad in (evil, "//evil.example", "/\\evil.example", "/\t/evil.example", "/\n/evil.example",
                "/x\r\nSet-Cookie: a=b", "https://evil.example/", "javascript:alert(1)", "", "/a?b=<c>",
                "/" + "a" * 300, None, ["/"], 7):
        assert ok(bad) == "/", bad


def test_name_picker_takes_any_name():
    """The Cleanup page's name picker carries each name as JSON inside an onclick attribute."""
    tricky = {"label": 'O"Brien &quot; <b> \' </script>', "given": 'O"Brien &quot;', "middle": "",
              "family": "<b> ' </script>", "company": "A&B"}
    h = web._name_editor({"id": 5, "names": [tricky]})
    onclick = next(a["onclick"] for t, a in tags(h) if t == "input" and a.get("type") == "radio")
    assert onclick.startswith("nm(5,") and onclick.endswith(")")
    assert json.loads(onclick[len("nm(5,"):-1]) == tricky, onclick
    assert "</script>" not in h and "<b>" not in h


def test_a_form_is_read_whole_or_refused():
    """0.14.2 read the first 64 KiB of any form and applied that as if it were all of it."""
    big = urllib.parse.urlencode([("plan_id", "1")] + [("item", str(n)) for n in range(40000)]
                                 + [("form_end", "1")]).encode()
    assert main.MAX_POST < len(big) < main.MAX_FORM_POST
    h = Fake({"Content-Length": str(len(big))}, big)
    assert h._body("/cleanup/apply") == big and not h.sent
    h = Fake({"Content-Length": str(len(big))}, big)         # signed in, another page (long notes): read whole too
    assert h._body("/contacts/0123456789ab/edit") == big and not h.sent
    huge = big * 6                                           # more than a page takes: refused, never cut
    assert main.MAX_FORM_POST < len(huge) < main.MAX_CLEANUP_POST
    h = Fake({"Content-Length": str(len(huge))}, huge)
    assert h._body("/settings") is None and h.sent[0][0] == 413 and h.close_connection
    assert h.rfile.read() == b"", "the refused body was left on the wire"
    h = Fake({"Content-Length": str(len(huge))}, huge)
    assert h._body("/cleanup/apply") == huge and not h.sent
    h = Fake({"Content-Length": str(len(big))}, big, signed_in=False)     # signed out: sent to sign in
    assert h._body("/cleanup/apply") is None and h.sent[0][0] == 303, h.sent
    h = Fake({"Content-Length": str(len(big))}, big, signed_in=False)     # signed out, a page open to all: refused
    assert h._body("/login/password") is None and h.sent[0][0] == 413, h.sent
    h = Fake({"Content-Length": str(main.MAX_CLEANUP_POST + 1)}, b"x")     # past every limit: not even read
    assert h._body("/cleanup/apply") is None and h.sent[0][0] == 413 and h.rfile.read() == b"x"
    h = Fake({"Content-Length": "500"}, b"plan_id=1&item=3")              # the body ends early
    assert h._body("/cleanup/apply") is None and h.sent[0][0] == 400
    for bad in ("abc", "-5", "1e3"):                                       # a length that is no number
        h = Fake({"Content-Length": bad}, b"x=1")
        assert h._body("/settings") is None and h.sent[0][0] == 400, bad
    assert Fake({}, b"")._body("/logout") == b""
    small = b"given=Pat&family=Example"
    assert Fake({"Content-Length": str(len(small))}, small)._body("/contacts/0123456789ab/edit") == small


def test_cleanup_form_must_arrive_complete():
    """The form ends with a marker field. Without it part of the form is missing, and nothing is applied."""
    item = {"id": 1, "kind": "tidy", "title": "Pat Example", "detail": "phone format", "default": True, "side": "google",
            "members": [{"side": "google", "id": "people/c1", "name": "Pat Example"}]}
    plan = {"created": 0, "items": [item], "counts": {}}
    pid = store.x("INSERT INTO cleanup_plans(created, plan) VALUES(?,?)", (0, json.dumps(plan)))
    st = {"running": False, "building": False, "done": 0, "total": 0, "log": [], "step": ""}
    page = web.cleanup_page(dict(plan, plan_id=pid, applied=None, result=None), st, "on")
    form = page[page.index('<form method="post" action="/cleanup/apply"'):]
    form = form[:form.index("</form>")]
    names = [a.get("name") for t, a in tags(form) if t in ("input", "textarea", "select") and a.get("name")]
    assert names[0] == "plan_id" and names[-1] == "form_end", names

    def post(fields):
        h = Fake()
        h._contact_write("/cleanup/apply", lambda k: fields.get(k, [""])[0], lambda k: fields.get(k, []))
        code, _, headers = h.sent[0]
        assert code == 303
        return urllib.parse.unquote_plus(headers["Location"])
    assert "incomplete" in post({"plan_id": [str(pid)], "item": ["1"]})
    assert not cleanup.state["running"]
    # with the marker it goes on to the next check (write mode is "test" here)
    assert "Write mode" in post({"plan_id": [str(pid)], "item": ["1"], "form_end": ["1"]})
    assert not cleanup.state["running"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
