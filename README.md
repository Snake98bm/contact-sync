# contact-sync

A small self-hosted Docker container that keeps **Microsoft 365 (Outlook/Exchange) contacts** and
**Google Contacts** in step, after cleaning them up first.

> **Status: 0.14.** Backup, a one-time cleanup you review and approve, and two-way sync are all
> working. Nothing is written until **write mode** is switched on in Settings, and every change keeps
> a copy first (contact history, recycle bin), so it can be undone. Only the contact calls listed in
> `app/net.py` can write; everything else is refused in code.

## What you get

- A web page behind **passkey or password** sign-in, over HTTPS with the container's own certificate authority:
  sign-in for both accounts, contacts, cleanup, sync, recycle bin, backups, settings.
- **Cleanup** (build a plan, tick what you want, apply). Nothing changes until you press Apply. Since 0.17 each
  person is one card (both accounts together) listing every exact change, like `5595550142 → +1 (559) 555-0142`,
  tagged with the account it applies to; combine and copy rows show what the result will hold.
  - **Tidy:** "Last, First" names, phone formatting, lowercase emails, notes and repeated addresses
    left behind by older sync tools. Any row can instead send that contact (both accounts) to the recycle bin.
  - **Combine** duplicates and link the copies in each account.
  - **Shared phones and emails:** decide per household; you can mark a number as rightly shared.
  - **Fix addresses:**
    - split an address typed into the street box into street, city, state and ZIP
    - fill a missing state from the ZIP (US addresses only; a foreign postal code is left alone)
    - look up a missing ZIP or city: first the US Census Bureau geocoder, then OpenStreetMap
      (only the street line, city and state are sent; see [PRIVACY.md](PRIVACY.md))
    - correct a wrong ZIP or a jumbled or misspelled street
    - offer the ZIP your other contacts in a one-ZIP town have
    - treat the same address typed two ways as one
  - Unsure fixes are shown in yellow to check. Every address can be edited, removed, or its whole
    contact sent to the recycle bin.
  - Before applying, the contacts being changed are backed up. Up to 10 contacts are changed at once.
- **Two-way sync** every hour: the newest edit wins field by field, with a conflict log. Deletes
  carry over to the other account and go to the recycle bin (kept 2 years, photos included). More
  than 10 deletes in one run wait for your OK.
  - A contact that only got a new id (moved to another Outlook folder, or deleted and added again)
    is not a delete: the link follows it and nothing is removed.
  - Emails, phones and addresses: each account keeps entries the other never had (Outlook holds
    3 emails and one address of a kind, Google more), so an edit on one side never deletes them.
  - A write that fails is tried again on the next run, and the run's details say what Outlook could
    not keep.
  - Safety stops (0.18): a run does nothing on a database where "Start syncing" was never completed
    (an empty or replaced database file would otherwise double the address book); more than 25 new
    contacts in one run, or more than 10 deletes, wait until you allow them, and the Sync page names them.
    A run stops when a different Microsoft or Google account is signed in than the one the links were
    made with.
  - Contacts are linked on their own only when the first and last names agree; two people who just share
    a company's main number are left for the Cleanup page.
  - Addresses go kind by kind: an edit of the work address never touches the home address the other
    account holds. Google's second address line and PO box are copied too.
- **Nightly backup** of both sides: raw API data (`.json.gz`, what a restore uses), photos, and a
  `.vcf` per side that any contacts app can import. Kept 30 days by default.
- An optional API key for scripts (`/api/status`, `/api/report`, `/api/backups`, `POST /api/run`).
- No dependencies beyond the Python standard library.

## Setup

### 1. Microsoft (Entra app registration)

1. [entra.microsoft.com](https://entra.microsoft.com) > **App registrations** > **New registration**.
   Name it, choose **Single tenant**, leave the redirect URI blank.
2. Copy the **Application (client) ID** into `MS_CLIENT_ID`, and your tenant id or domain into `MS_TENANT`.
3. **Authentication** > **Allow public client flows** = **Yes** (sign-in uses a device code; no secret).
4. **API permissions** > Microsoft Graph > Delegated: `Contacts.ReadWrite`, `offline_access`
   (`User.Read` is already there). Then **Grant admin consent**.

### One-way sync from a work account (`ONE_WAY`)

Set `ONE_WAY=microsoft-to-google` to only ever **read** the Microsoft 365 account (for example a work
mailbox) and keep its contacts in Google:

- Sign-in asks only for `Contacts.Read`; on top of that every write to Microsoft Graph is refused
  before it leaves the container.
- Starting the sync copies every Microsoft 365 contact to Google (or links it to the same person there).
- Changes and deletes in Microsoft 365 go to Google. An edit made in Google stays there until that field
  changes in Microsoft 365; a contact deleted in Google is only unlinked; contacts new in Google are left alone.
- For an account in another organization, the app registration must be **Multitenant** and
  `MS_TENANT=organizations`; that organization may have to approve the app.
- Run it as its own container (own data folder) next to a two-way one if you need both.

### Optional: a work account copied into Google (`WORK_MS_CLIENT_ID`)

A second Microsoft 365 account (for example your work mailbox) can be added to the same app. It is only
ever **read** (`Contacts.Read`) and its contacts are copied one way into Google before each sync run; the
two-way sync then carries them on to your main Microsoft 365 account.

1. Register an app (any tenant you manage) with **Multiple Entra ID tenants**, **Allow public client flows**
   = Yes, and delegated Graph permissions `Contacts.Read` and `offline_access`. If the work organization
   doesn't let users approve apps, an admin there approves it once.
2. Set `WORK_MS_CLIENT_ID` to its client id (and `WORK_MS_TENANT` if not `organizations`), redeploy, and
   sign in from the **Work account** card on the dashboard.

What it does: new work contacts are created in Google, or linked to the same person you already have
(work emails/phones/addresses are added and empty fields filled; your own data is not overwritten).
Changes in the work account go to Google; edits in Google stay there. A work contact that is deleted
removes the Google copy only if this app made it (more deletes than the Sync page's limit in one run are held
back until you click "Run now, allow deletes"). A Google copy you delete is never copied again. A contact
moved to another folder in the work account keeps its Google copy. The work copy runs only while the sync is
on, one run at a time, never during a cleanup. In write mode "test" only "Contact-Sync Test…" contacts are
copied.

The Google contacts this copy creates (and their Microsoft 365 copies) mirror the read-only work account, so the
Cleanup page leaves them out and never changes them; a person you already had, that a work contact was linked to,
is yours and is cleaned as usual.

If duplicates were ever made (0.16.0 could run several copies at once), `tools/remove-work-copy-duplicates.py`
removes the unlinked copies the work copy created: see the file for how to run it (dry run by default).

### 2. Google (Cloud project + OAuth client)

1. [console.cloud.google.com](https://console.cloud.google.com): new project, enable **People API**.
2. **Google Auth Platform** > Get started: External audience.
3. **Data access**: add the scopes `https://www.googleapis.com/auth/contacts` and
   `https://www.googleapis.com/auth/userinfo.email` (the second only shows which account is linked).
4. **Branding**: a home page and privacy policy link (this repo and its `PRIVACY.md` are fine).
5. **Audience** > **Publish app** so it says *In production*. In *Testing*, Google ends the sign-in
   every 7 days. You'll see an "unverified app" warning when signing in; that's expected for your own app.
6. **Clients** > Create client > **Desktop app**. Put its id and secret in `GOOGLE_CLIENT_ID` /
   `GOOGLE_CLIENT_SECRET`.

### 3. Run it

```sh
cp .env.example .env      # fill it in
mkdir -p data && sudo chown 1000:1000 data
docker compose up -d --build
```

1. Open `http://<server>:8080/cert`, download the certificate and install it as a trusted root on
   each device you'll use (steps for Windows, iPhone, Android and Mac are on that page).
2. Open `https://<name in TLS_NAMES>:8443`. Create a passkey or a password with the one-time **setup code**
   from the container log (`docker logs contact-sync`).
3. Sign in to each account from the dashboard:

- **Microsoft:** the page shows a code; enter it at microsoft.com/devicelogin.
- **Google:** open the link, sign in, allow contacts. The browser then lands on an
  `http://localhost/?state=…&code=…` address that doesn't load. Copy that address and paste it
  into the page. (The container can't receive Google's redirect itself.)

Then click **Back up and build report now**.

### Sign-in and HTTPS

- **Passkeys and/or a password.** The first one needs the setup code from the log; manage both (and
  more passkeys, one per device) under Settings. Locked out? Delete `data/auth.json` and restart; a new code is logged.
- **Private certificate authority.** On first start the container makes its own CA (10 years) and a
  site certificate from it (2 years, renewed automatically). The CA carries name constraints, so it
  can only vouch for the names in `TLS_NAMES`. Passkeys need a certificate the browser trusts,
  which is why it gets installed rather than clicked past. The site is always used at one name
  (`PUBLIC_HOST`, or the first dotted name in `TLS_NAMES`); other names redirect there.
- Plain HTTP only redirects, except `/healthz` and the certificate download. To start over with a
  new CA, delete `data/tls/` and restart (then install the new one).
- **API keys**: make and revoke named keys under Settings (stored only as a hash), or set `API_KEY`. Send
  `Authorization: Bearer <key>` to `/api/status`, `/api/report`, `/api/backups`, `/api/setup-code`, `POST /api/run`.

On a macvlan network the container can take its address by DHCP and register its name with your
router (`DHCP=1`, `DHCP_HOSTNAME`); see the comment at the top of `compose.yaml`.

## Tests

```sh
docker run --rm --entrypoint sh local/contact-sync:<version> -c "for t in /tests/test_*.py; do python \$t || exit 1; done"
```

Tests use made-up contacts only.

## License

MIT. See [PRIVACY.md](PRIVACY.md) for what happens to your data (it stays on your server).
