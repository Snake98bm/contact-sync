"""Microsoft 365 contacts through Microsoft Graph (delegated, device-code sign-in, no client secret)."""
import logging
import os
import threading
import time
import urllib.parse

import net
import store

log = logging.getLogger("microsoft")

CLIENT_ID = os.environ.get("MS_CLIENT_ID", "").strip()
TENANT = os.environ.get("MS_TENANT", "").strip() or "organizations"
# one-way: read permission only, so the account never even allows a write
SCOPES = "offline_access User.Read " + ("Contacts.Read" if net.ONE_WAY else "Contacts.ReadWrite")
GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = f"https://login.microsoftonline.com/{urllib.parse.quote(TENANT)}/oauth2/v2.0"


# Exchange's hidden system contact folders (addresses collected from mail, cached directory entries). If the
# service ever lists them, they are not read as part of the address book.
HIDDEN_FOLDERS = {"recipient cache", "gal contacts", "organizational contacts", "peoplecentricconversation buddies",
                  "{06967759-274d-40b2-a3eb-d7f9e73727d7}", "{a9e2bc46-b3a0-4243-b315-60d991004455}",
                  "companies", "externalcontacts"}


class Account:
    """One signed-in Microsoft 365 account. MAIN is the two-way one; WORK (optional) is a second account
    that is only ever read (Contacts.Read) and copied one way into Google (see worksync.py)."""

    def __init__(self, key, client_id, tenant, scopes, label):
        self.key, self.client_id, self.scopes, self.label = key, client_id, scopes, label
        self.login = f"https://login.microsoftonline.com/{urllib.parse.quote(tenant or 'organizations')}/oauth2/v2.0"
        self._refresh_lock = threading.Lock()

    def configured(self):
        return bool(self.client_id)

    def _save(self, tok):
        old = store.load_tokens().get(self.key, {})
        store.save_token(self.key, {
            "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token") or old.get("refresh_token"),
            "expires": time.time() + int(tok.get("expires_in", 3600)) - 120,
            "account": old.get("account"), "user_id": old.get("user_id"),
            "signed_in": old.get("signed_in") or time.time()})

    def access_token(self):
        with self._refresh_lock:
            t = store.load_tokens().get(self.key)
            if not t or not t.get("refresh_token"):
                raise RuntimeError(f"Not signed in to {self.label}")
            if t.get("expires", 0) > time.time():
                return t["access_token"]
            try:
                tok = net.request("POST", f"{self.login}/token", form={
                    "grant_type": "refresh_token", "client_id": self.client_id,
                    "refresh_token": t["refresh_token"], "scope": self.scopes})
            except net.HttpError as e:
                if e.json().get("error") in ("invalid_grant", "interaction_required"):
                    store.save_token(self.key, {**t, "broken": e.json().get("error_description", "")[:300]})
                    raise RuntimeError(f"{self.label} sign-in expired or was revoked. Sign in again.") from None
                raise
            self._save(tok)
            t = store.load_tokens()[self.key]
            t.pop("broken", None)
            store.save_token(self.key, t)
            return t["access_token"]

    def get(self, url):
        return net.request("GET", url, headers={"Authorization": f"Bearer {self.access_token()}",
                                                "Prefer": 'outlook.body-content-type="text"'})

    def get_contact(self, cid):
        return self.get(f"{GRAPH}/me/contacts/{_cid(cid)}")

    def _paged(self, url):
        out = []
        while url:
            r = self.get(url)
            out.extend(r.get("value", []))
            url = r.get("@odata.nextLink")
        return out

    def _folders(self):
        """Every contact folder, including nested ones, as (id, path)."""
        found = []

        def walk(url, prefix):
            for f in self._paged(url):
                if not prefix and (f.get("displayName") or "").strip().lower() in HIDDEN_FOLDERS:
                    continue            # Outlook's own system folders: not contacts you made
                path = f"{prefix}/{f['displayName']}" if prefix else f["displayName"]
                found.append((f["id"], path))
                walk(f"{GRAPH}/me/contactFolders/{f['id']}/childFolders?$top=100", path)

        walk(f"{GRAPH}/me/contactFolders?$top=100", "")
        return found

    def fetch_all(self):
        """All contacts: the default Contacts folder plus every other folder. Each raw contact gets
        a '_folder' key with its folder path. Returns (contacts, folders)."""
        contacts, seen = [], set()

        def add(items, path):
            for c in items:
                if c["id"] not in seen:          # never count a contact twice
                    seen.add(c["id"])
                    c["_folder"] = path
                    contacts.append(c)

        add(self._paged(f"{GRAPH}/me/contacts?$top=250"), "Contacts")
        folders = self._folders()
        for fid, path in folders:
            add(self._paged(f"{GRAPH}/me/contactFolders/{fid}/contacts?$top=250"), path)
        return contacts, [{"id": i, "path": p} for i, p in folders]

    def status(self):
        t = store.load_tokens().get(self.key)
        if not self.configured():
            return {"state": "unconfigured"}
        if not t or not t.get("refresh_token"):
            return {"state": "signed_out"}
        if t.get("broken"):
            return {"state": "broken", "account": t.get("account"), "error": t["broken"]}
        if not t.get("account"):
            return {"state": "ok", "account": None,
                    "note": "Account email not known. Click Sign in again (with the same account) to show it."}
        return {"state": "ok", "account": t.get("account")}


MAIN = Account("microsoft", CLIENT_ID, TENANT, SCOPES, "Microsoft")
# The work account: read only, whatever happens (Contacts.Read; worksync.py never calls a write).
WORK = Account("microsoft_work", os.environ.get("WORK_MS_CLIENT_ID", "").strip(),
               os.environ.get("WORK_MS_TENANT", "").strip() or "organizations",
               "offline_access User.Read Contacts.Read", "the work account")


def configured():
    return MAIN.configured()


class DeviceLogin:
    """One device-code sign-in at a time. start() returns the code to show; a thread polls until done."""

    def __init__(self, acct=None):
        self.acct = acct or MAIN
        self.state = {}          # user_code, verification_uri, expires, status, error
        self._lock = threading.Lock()

    def start(self):
        with self._lock:
            if self.state.get("status") == "waiting" and self.state.get("expires", 0) > time.time():
                return self.state
            r = net.request("POST", f"{self.acct.login}/devicecode",
                            form={"client_id": self.acct.client_id, "scope": self.acct.scopes})
            self.state = {"user_code": r["user_code"], "verification_uri": r["verification_uri"],
                          "expires": time.time() + int(r.get("expires_in", 900)), "status": "waiting",
                          "error": ""}
            threading.Thread(target=self._poll, args=(r["device_code"], int(r.get("interval", 5))),
                             daemon=True).start()
            return self.state

    def _poll(self, device_code, interval):
        a = self.acct
        while time.time() < self.state["expires"]:
            time.sleep(interval)
            try:
                tok = net.request("POST", f"{a.login}/token", form={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": a.client_id, "device_code": device_code})
            except net.HttpError as e:
                err = e.json().get("error", "")
                if err == "authorization_pending":
                    continue
                if err == "slow_down":
                    interval += 5
                    continue
                self.state.update(status="failed", error=e.json().get("error_description", str(e))[:300])
                log.warning("%s sign-in failed: %s", a.label, err or e)
                return
            except Exception as e:      # network trouble: keep trying until the code expires
                log.warning("%s sign-in poll: %s", a.label, e)
                continue
            me = {}
            try:
                me = net.request("GET", f"{GRAPH}/me?$select=id,displayName,mail,userPrincipalName",
                                 headers={"Authorization": f"Bearer {tok['access_token']}"})
            except Exception as e:
                log.warning("signed in, but reading the account name failed: %s", e)
            if not me.get("id"):
                # without knowing which account this is, the checks against the wrong account can't work
                self.state.update(status="failed", error="Signed in, but contact-sync could not check which account "
                                  "this is, so nothing was saved. Try again in a minute.")
                return
            email = me.get("mail") or me.get("userPrincipalName")
            main = store.load_tokens().get(MAIN.key) or {}
            if a is not MAIN and me and (me.get("id") and me.get("id") == main.get("user_id")
                                         or (email or "").lower() == (main.get("account") or "").lower()):
                # the work card signed in with the main account: the main mailbox would be read as the work one
                self.state.update(status="failed", error="That is the main Microsoft 365 account. Sign in to the "
                                  "work account here (nothing was changed).")
                log.warning("work account sign-in refused: it is the main account")
                return
            a._save(tok)
            if me:
                store.save_token(a.key, {**store.load_tokens()[a.key], "account": email, "user_id": me.get("id")})
            self.state.update(status="done")
            log.info("%s sign-in complete", a.label)
            return
        self.state.update(status="failed", error="The code expired. Start again.")


def _save(tok):
    MAIN._save(tok)


def access_token():
    return MAIN.access_token()


def get(url):
    return MAIN.get(url)


def _send(method, url, body=None):
    return net.request(method, url, body=body, headers={"Authorization": f"Bearer {access_token()}"})


def _cid(cid):
    return urllib.parse.quote(cid, safe="")


def get_contact(cid):
    return get(f"{GRAPH}/me/contacts/{_cid(cid)}")


def create_contact(body):
    """Only works inside net.writes_allowed() (see writer.py)."""
    return _send("POST", f"{GRAPH}/me/contacts", body)


def update_contact(cid, body):
    return _send("PATCH", f"{GRAPH}/me/contacts/{_cid(cid)}", body)


def delete_contact(cid):
    """Outlook moves it to Deleted Items."""
    return _send("DELETE", f"{GRAPH}/me/contacts/{_cid(cid)}")


def get_photo(cid):
    """The contact's photo as bytes, or None if it has none."""
    return net.request_bytes("GET", f"{GRAPH}/me/contacts/{_cid(cid)}/photo/$value",
                             headers={"Authorization": f"Bearer {access_token()}"})


def put_photo(cid, data, content_type="image/jpeg"):
    """Only works inside net.writes_allowed()."""
    return net.request_bytes("PUT", f"{GRAPH}/me/contacts/{_cid(cid)}/photo/$value", data=data,
                             content_type=content_type, headers={"Authorization": f"Bearer {access_token()}"})


def _paged(url):
    return MAIN._paged(url)


def _folders():
    return MAIN._folders()


def fetch_all():
    """All contacts of the main account (see Account.fetch_all)."""
    return MAIN.fetch_all()


def status():
    return MAIN.status()
