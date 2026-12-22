"""The one-time cleanup: plan every change, let the owner tick what to do, then apply it.

Plan (built from a fresh read of both accounts):
- tidy:    per contact: remove the "Contact Imported" notes block, rebuild "Last, First" names,
           phones as +1 (559) 555-1234, lowercase emails, decode &amp; and similar codes.
- combine: one person with copies to merge (duplicates on a side, and/or a one-sided contact
           in each account that is the same person): every email, phone, address and note is
           kept, one copy per side remains, extra copies go to the recycle bin, and the two sides
           are linked for sync.
- copy:    a contact on one side only is created on the other and linked.
- label:   delete a Google label (its contacts stay).
- category: give the Outlook copies of a Google label's members an Outlook category.
Safe items start ticked; judgement calls start unticked.

Apply: a fresh backup first, then the ticked items in that order. Every change goes through
writer.py (history, recycle bin, write mode) and each item is re-read before it is changed.
"""
import html
import json
import re
import logging
import threading
import time

import addr
import clean
import google
import model
import msgraph
import par
import store
import sync
import worksync
import writer

log = logging.getLogger("cleanup")
LABEL = {"microsoft": "Microsoft 365", "google": "Google"}
ORDER = ("tidy", "address", "match", "combine", "shared", "copy", "label", "category")
PLAN_LAYOUT = 3           # 2 = 0.17.0: one card per person, work contacts by link and domain left out
                          # 3 = 0.19.0: each member carries its last-changed stamp ("upd"), checked at Apply
PAUSE = 0.2               # between items, per worker (net.py also paces each service and slows on 429)

SCHEMA = """
CREATE TABLE IF NOT EXISTS cleanup_plans(id INTEGER PRIMARY KEY, created REAL, plan TEXT, applied REAL, result TEXT);
-- a phone/email the owner said is rightly shared by these people (a household): not asked about again
CREATE TABLE IF NOT EXISTS shared_ok(kind TEXT, value TEXT, people TEXT, ts REAL, PRIMARY KEY(kind, value, people));
"""


def _people_key(names):
    return " | ".join(sorted({(n or "").strip().lower() for n in names}))

WHAT = {"tidy": "Tidying", "address": "Fixing the address of", "match": "Making both copies match:", "combine": "Combining", "shared": "Shared number/email:",
        "copy": "Copying", "label": "Google label", "category": "Outlook category"}
state = {"running": False, "step": "", "done": 0, "total": 0, "log": [], "plan_id": None,
         "building": False, "build_step": "", "build_error": ""}
_lock = threading.Lock()


def init():
    with store.connect() as db:
        db.executescript(SCHEMA)


# ---------- record transforms ----------

_CODE = re.compile(r"&(?:#\d+|#x[0-9a-f]+|[a-z][a-z0-9]*);", re.I)


def _unescape(s):
    """Web-page codes left by an older tool (“&amp;”) back to characters. Only complete codes with their “;”:
    “Print&copy Shop” is a name, not a code."""
    return " ".join(_CODE.sub(lambda m: html.unescape(m.group(0)), s or "").split())


def _addr_quality(a):
    """Which of two copies of one address to keep: more parts filled in (ZIP, state...), then one whose street
    doesn't repeat a line ("P.O. Box 3453 / P.O. Box 3453", Fred Gray Dec 21), then the longer spelling."""
    lines = [" ".join(x.split()).lower() for x in (a.get("street") or "").splitlines() if x.strip()]
    filled = sum(1 for k in ("street", "city", "region", "postal", "country") if (a.get(k) or "").strip())
    return filled, len(lines) == len(set(lines)), len(model.addr_line(a))


def tidy(c, region="US"):
    """(tidied editable record, reasons) for one contact in the common shape."""
    rec = model.editable(c)
    reasons = []
    own, block = clean.split_import_block(rec.get("notes") or "")
    if block:
        if rec.get("addr") or "street" not in block.lower():
            rec["notes"] = own
            reasons.append("remove “Contact Imported” block")
        else:
            reasons.append("keep “Contact Imported” block (its address isn't in the address fields)")
    # the same address listed twice (left by an older sync tool), even under two types (Work + Other):
    # keep the most complete one, and Work/Home over Other
    kept, repeats = [], 0
    for a in rec.get("addr") or []:
        same = next((k for k in kept if _street_key(k) and _street_key(k) == _street_key(a)
                     and _no_clash(k, a)), None)
        if same is None:
            kept.append(dict(a))
            continue
        repeats += 1
        typ = same.get("type") if (same.get("type") or "other") != "other" else (a.get("type") or same.get("type"))
        if _addr_quality(a) > _addr_quality(same):
            same.update(a)
        same["type"] = typ
    if repeats:
        rec["addr"] = kept
        reasons.append(f"remove repeated address{'es' if repeats > 1 else ''}")
    comp = (rec.get("company") or "").strip()
    if comp and re.fullmatch(r"[\d\s().+\-]{7,}", comp) and len(re.sub(r"\D", "", comp)) >= 7:
        # a phone number typed into the company box: move it to the phones
        rec["company"] = ""
        rec["phones"] = list(rec.get("phones") or []) + [{"value": comp, "type": "mobile"}]
        reasons.append("move phone number out of the company field")
    phones, reformatted, dupes = [], False, 0
    for p in rec.get("phones") or []:
        e164, ext = clean.norm_phone(p["value"], region)
        v = clean.pretty_phone(e164, ext) if e164 else p["value"]
        key = (e164, ext) if e164 else " ".join(p["value"].split()).lower()
        same = next((x for x in phones
                     if ((clean.norm_phone(x["value"], region)[0], clean.norm_phone(x["value"], region)[1])
                         if clean.norm_phone(x["value"], region)[0] else " ".join(x["value"].split()).lower())
                     == key), None)
        if same is not None:
            dupes += 1                       # same number listed twice: one row, with the best label
            if phone_rank(p.get("type")) < phone_rank(same.get("type")):
                same["type"] = p.get("type")
            continue
        reformatted |= v != p["value"]
        phones.append(dict(p, value=v))
    if reformatted or dupes:
        rec["phones"] = phones
        if reformatted:
            reasons.append("phone format")
        if dupes:
            reasons.append(f"remove duplicate phone{'s' if dupes > 1 else ''}")
    emails = []
    for e in rec.get("emails") or []:
        if e.strip().lower() not in emails:
            emails.append(e.strip().lower())
    if emails != (rec.get("emails") or []):
        rec["emails"] = emails
        reasons.append("lowercase emails")
    for k in ("given", "middle", "family", "company", "title"):
        v = _unescape(rec.get(k))
        if v != (rec.get(k) or ""):
            rec[k] = v
            if "fix name codes/spaces" not in reasons:
                reasons.append("fix name codes/spaces")
    if c["side"] == "google" and ", " in (c.get("shown_as") or "") and (rec.get("given") or rec.get("family")):
        reasons.append("name order “Last, First” → “First Last”")
    return rec, [r for r in reasons if not r.startswith("keep")], [r for r in reasons if r.startswith("keep")]


# ---------- what exactly changes (shown on the page and in the "what happened" log) ----------

def _pkey(v, region):
    e164, ext = clean.norm_phone(v, region)
    return (e164, ext) if e164 else " ".join((v or "").split()).lower()


def changes(c, rec, region="US"):
    """The exact before → after of tidying one contact: [{"field", "before", "after"}]. before "" = an
    action with nothing to show on the left (like removing the import block)."""
    out = []
    add = lambda field, before, after: out.append({"field": field, "before": before, "after": after})
    old = model.editable(c)
    shown = c.get("shown_as") or ""
    before_name = shown if c["side"] == "google" and ", " in shown else model.display_name(
        {k: old.get(k) or "" for k in ("given", "middle", "family", "company")})
    after_name = model.display_name(rec)
    if before_name and after_name and before_name != after_name:
        add("Name", before_name, after_name)
    for k, label in (("company", "Company"), ("title", "Job title")):
        if (old.get(k) or "") != (rec.get(k) or ""):
            add(label, old.get(k) or "", rec.get(k) or "(empty)")
    # phones: each old number to what it becomes (reformatted, or dropped as a repeat), and any new one
    new_by = {}
    for p in rec.get("phones") or []:
        new_by.setdefault(_pkey(p["value"], region), p["value"])
    used = set()
    for p in old.get("phones") or []:
        k = _pkey(p["value"], region)
        after = new_by.get(k)
        if k in used:
            add("Phone", p["value"], f"removed (same number as {after})" if after else "removed")
        elif after is not None and after != p["value"]:
            add("Phone", p["value"], after)
        used.add(k)
    old_keys = {_pkey(p["value"], region) for p in old.get("phones") or []}
    for k, v in new_by.items():
        if k not in old_keys:
            add("Phone", "", f"add {v}" + (" (moved out of the company field)"
                                           if _pkey(old.get("company") or "", region) == k else ""))
    # emails
    seen = set()
    for e in old.get("emails") or []:
        low = e.strip().lower()
        if low in seen:
            add("Email", e, "removed (listed twice)")
        elif e != low:
            add("Email", e, low)
        seen.add(low)
    # addresses listed twice
    # (counted, so an exact copy of an address that stays still shows as removed)
    left = {}
    for a in rec.get("addr") or []:
        left[model.addr_line(a).lower()] = left.get(model.addr_line(a).lower(), 0) + 1
    for a in old.get("addr") or []:
        line = model.addr_line(a)
        if left.get(line.lower(), 0) > 0:
            left[line.lower()] -= 1
        else:
            add("Address", line, "removed (the same address is listed twice)")
    if (old.get("notes") or "") != (rec.get("notes") or ""):
        own, block = clean.split_import_block(old.get("notes") or "")
        n = len([x for x in block.splitlines() if x.strip()])
        add("Notes", "", f"remove the “Contact Imported” block ({n} line{'s' if n != 1 else ''})"
            + ("; your own notes stay" if own else ""))
    return out


def change_text(chs):
    """One line for the log: 'phone 5595550142 → +1 (559) 555-0142; email ...'."""
    return "; ".join(f"{x['field'].lower()} {x['before']} → {x['after']}" if x["before"]
                     else f"{x['field'].lower()}: {x['after']}" for x in chs)


MATCH_FIELDS = (("company", "Company"), ("title", "Job title"), ("birthday", "Birthday"), ("notes", "Notes"))


def match_adds(ms_rec, g_rec, region="US"):
    """What each copy of one linked person lacks that the other copy has (add only, nothing is removed):
    ({"microsoft": [change], "google": [change]}, [what won't fit in Outlook]). A change is
    {"field", "before": "", "after": "add ...", "key", "value"}: key/value say what to add on apply.
    The sync copies a field only when it changes, so copies that differed when they were linked stay
    different until this evens them out (Brad, Dec 21 2026: Karl Richards' work fax only in Google)."""
    recs = {"microsoft": ms_rec, "google": g_rec}
    out, noroom = {"microsoft": [], "google": []}, []
    for to in ("microsoft", "google"):
        mine, theirs = recs[to], recs[sync.OTHER[to]]
        add = lambda field, after, key, value: out[to].append(
            {"field": field, "before": "", "after": after, "key": key, "value": value})
        have = {_pkey(p["value"], region) for p in mine.get("phones") or []}
        new = [p for p in theirs.get("phones") or [] if _pkey(p["value"], region) not in have]
        if new and to == "microsoft":
            fit = model.outlook_fit("phones", list(mine.get("phones") or []) + new)
            noroom += [f"phone {p['value']}" for p in new if not any(p is x for x in fit)]
            new = [p for p in new if any(p is x for x in fit)]
        for p in new:
            add("Phone", f"add {p['value']}" + (f" ({p.get('type')})" if p.get("type") else ""), "phones", p)
        have = {e.strip().lower() for e in mine.get("emails") or []}
        new = [e for e in theirs.get("emails") or [] if e.strip().lower() not in have]
        if new and to == "microsoft":
            room = max(0, 3 - len(mine.get("emails") or []))
            noroom += [f"email {e}" for e in new[room:]]
            new = new[:room]
        for e in new:
            add("Email", f"add {e}", "emails", e)
        key = lambda a: _street_key(a) or model.addr_line(a).lower()
        have = {key(a) for a in mine.get("addr") or []}
        kinds = {model.GRAPH_ADDR.get(a.get("type"), "otherAddress") for a in mine.get("addr") or []}
        for a in theirs.get("addr") or []:
            if key(a) in have:
                continue
            if to == "microsoft":
                kind = model.GRAPH_ADDR.get(a.get("type"), "otherAddress")
                if kind in kinds:
                    noroom.append(f"{a.get('type') or 'other'} address {model.addr_line(a)}")
                    continue
                kinds.add(kind)
            have.add(key(a))
            add("Address", f"add {model.addr_line(a)}" + (f" ({a.get('type')})" if a.get("type") else ""), "addr", a)
        for k, label in MATCH_FIELDS:
            if not (mine.get(k) or "").strip() and (theirs.get(k) or "").strip():
                v = theirs[k]
                add(label, "add " + (v if len(v) <= 80 else v[:80] + "…"), k, v)
    return out, noroom


def _with_adds(rec, adds):
    rec = dict(rec)
    for x in adds:
        if x["key"] in ("phones", "emails", "addr"):
            rec[x["key"]] = list(rec.get(x["key"]) or []) + [x["value"]]
        elif not (rec.get(x["key"]) or "").strip():
            rec[x["key"]] = x["value"]
    return rec


def fix_cards(items):
    """Tidy and address items grouped into one card per person (both accounts together), in plan order.
    An item from an older plan (no "pkey") is a card of its own."""
    cards, at = [], {}
    for i in items:
        if i["kind"] not in ("tidy", "address", "match"):
            continue
        k = i.get("pkey") or f"item{i['id']}"
        if k not in at:
            at[k] = len(cards)
            cards.append([])
        cards[at[k]].append(i)
    return cards


def _result(contacts, rec, region):
    """What a combined contact ends up holding, and what each account gains, for the Combine card."""
    sides = sorted({c["side"] for c in contacts}, key=lambda s: s != "microsoft")
    had = {s: [c for c in contacts if c["side"] == s] for s in sides}

    def new_to(test):
        return [s for s in sides if not any(test(c) for c in had[s])]
    phones = [{"value": clean.pretty_phone(*clean.norm_phone(p["value"], region))
               if clean.norm_phone(p["value"], region)[0] else p["value"], "type": p.get("type") or "",
               "new_to": new_to(lambda c, p=p: any(_pkey(x["value"], region) == _pkey(p["value"], region)
                                                   for x in c.get("phones") or []))}
              for p in rec.get("phones") or []]
    emails = [{"value": e, "new_to": new_to(lambda c, e=e: e.lower() in [x.strip().lower() for x in c.get("emails") or []])}
              for e in rec.get("emails") or []]
    addrs = [{"value": model.addr_line(a), "new_to": new_to(
        lambda c, a=a: model.addr_line(a).lower() in [model.addr_line(x).lower() for x in c.get("addr") or []])}
        for a in rec.get("addr") or []]
    return {"sides": sides, "phones": phones, "emails": emails, "addr": addrs,
            "extra": {s: len(had[s]) - 1 for s in sides if len(had[s]) > 1}}


def phone_rank(phone_type):
    """Which label wins when one number is listed more than once (owner's order): mobile, work, other, home."""
    t = (phone_type or "other").lower()
    if "mobile" in t or t in ("cell", "iphone"):
        return 0
    if t.startswith("work") or t in ("business", "main", "company"):
        return 1
    if t.startswith("home"):
        return 3
    return 2


def combine_recs(recs, region="US"):
    """One record holding everything from several copies of the same person."""
    if len(recs) == 1:
        return dict(recs[0])
    filled = lambda r: sum(1 for k in model.EDIT_FIELDS if r.get(k))
    out = dict(max(recs, key=filled))
    named = max(recs, key=lambda r: len(model.display_name(r)))
    for k in ("given", "middle", "family"):
        out[k] = named.get(k) or out.get(k) or ""
    for k in ("company", "title", "birthday"):
        out[k] = out.get(k) or next((r[k] for r in recs if r.get(k)), "")
    emails, phones, addr, notes = [], [], [], []
    for r in recs:
        for e in r.get("emails") or []:
            if e.lower() not in [x.lower() for x in emails]:
                emails.append(e)
        for p in r.get("phones") or []:
            # the number with its extension: “… x204” is another line than the main number
            pk = lambda v: (clean.norm_phone(v, region)[0] or v, clean.norm_phone(v, region)[1])
            key = pk(p["value"])
            same = next((x for x in phones if pk(x["value"]) == key), None)
            if same is None:
                phones.append(dict(p))
            elif phone_rank(p.get("type")) < phone_rank(same.get("type")):
                same["type"] = p.get("type")
        for a in r.get("addr") or []:
            if model.addr_line(a).lower() not in [model.addr_line(x).lower() for x in addr]:
                addr.append(a)
        n = (r.get("notes") or "").strip()
        if n and not any(n in x for x in notes):                 # not already inside a note that is kept
            notes = [x for x in notes if x not in n] + [n]       # it replaces shorter notes it contains
    out.update(emails=emails, phones=phones, addr=addr, notes="\n\n".join(notes))
    return out


def name_options(contacts):
    """The different names the copies have, for the owner to pick from when combining."""
    out, seen = [], set()
    for c in sorted(contacts, key=lambda c: -len(c.get("name") or "")):
        given, middle, family = (_unescape(c.get(k)) for k in ("given", "middle", "family"))
        company = _unescape(c.get("company"))
        label = " ".join(x for x in (given, middle, family) if x) or company
        if label and label.lower() not in seen:
            seen.add(label.lower())
            out.append({"label": label, "given": given, "middle": middle, "family": family,
                        "company": company if not (given or family) else ""})
    return out


def apply_name(rec, choice):
    """Put the chosen name on a combined record. choice: {"given","middle","family"} or a company-only
    name {"company"} (then the person-name fields are cleared)."""
    if not choice:
        return rec
    rec = dict(rec)
    c = {k: _unescape(choice.get(k)) for k in ("given", "middle", "family", "company")}
    if c["given"] or c["family"] or c["middle"]:
        rec.update(given=c["given"], middle=c["middle"], family=c["family"])
        if c["company"]:
            rec["company"] = c["company"]
    elif c["company"]:
        rec.update(given="", middle="", family="", company=c["company"])
    return rec


# ---------- plan ----------

def build_plan(progress=None):
    say = progress or (lambda text: None)
    say("Reading both accounts")
    data, _, names = sync._fetch()
    region = store.load_settings().get("default_region", "US")
    contacts = [sync.common(s, raw, names) for s in sync.SIDES for raw in data[s].values()]
    ro = worksync.read_only_ids(contacts)   # anything from the read-only work account: left alone
    contacts = [c for c in contacts if (c["side"], c["id"]) not in ro]
    rep = clean.analyse(contacts, region, sync.link_pairs())
    linked = {("microsoft", lk["ms_id"]) for lk in sync.links()} | {("google", lk["g_id"]) for lk in sync.links()}
    items = []

    by_id = {(c["side"], c["id"]): c for c in contacts}

    def add(kind, title, detail, members, default, **extra):
        item = {"id": len(items) + 1, "kind": kind, "title": title, "detail": detail, "default": default,
                "members": [{"side": c["side"], "id": c["id"], "name": c["name"]} for c in members], **extra}
        if kind in ("combine", "shared"):
            item["names"] = name_options([by_id[(c["side"], c["id"])] for c in members
                                          if (c["side"], c["id"]) in by_id])
        if kind == "combine":
            full = [by_id[(c["side"], c["id"])] for c in members if (c["side"], c["id"]) in by_id]
            if full:
                recs = [tidy(c, region)[0] for c in full]
                item["result"] = _result(full, combine_recs(recs, region), region)
                # copies that disagree: one value is kept, so the owner should see which
                differ = []
                for k, label in (("birthday", "birthday"), ("company", "company"), ("title", "job title")):
                    vals = list(dict.fromkeys((r.get(k) or "").strip() for r in recs if (r.get(k) or "").strip()))
                    if len(vals) > 1:
                        differ.append(f"{label} ({' / '.join(vals)})")
                if differ:
                    item["detail"] += ". The copies disagree on " + ", ".join(differ) + ": one is kept, check it"
                    if any(d.startswith("birthday") for d in differ):
                        item["default"] = False
        items.append(item)

    # combine: duplicates, then possible matches between one-sided contacts
    in_combine = set()
    for p in rep["duplicates"]:
        keys = {clean.name_key(c) for c in p["members"]} - {""}
        # ticked in advance only when every pair has the same first and last name (any alphabet)
        same = len(keys) <= 1 and all(clean.same_person_name(a, b) for i, a in enumerate(p["members"])
                                      for b in p["members"][i + 1:])
        add("combine", p["name"] or "(no name)",
            f"{p['ms']} in Microsoft 365, {p['google']} in Google → one in each"
            + ("" if same else ". Names differ: check they are really the same"),
            p["members"], same)
        in_combine |= {(c["side"], c["id"]) for c in p["members"]}
    for g in rep["possible"]:
        mem = [c for pp in g["people"] for c in pp["members"] if (c["side"], c["id"]) not in in_combine]
        sides = {c["side"] for c in mem}
        if len(sides) < 2:               # (an already linked copy is fine: the extra one merges into it)
            continue
        same = not g["name"].startswith("same ")
        # ticked in advance only for a full name (two words or more) whose readable phones and emails don't
        # disagree: two different people called “Mike”, or with other numbers, are left for the owner to decide
        side_keys = {s: set().union(*[clean.keys(c, region) for c in mem if c["side"] == s]) for s in sides}
        clash = all(side_keys.values()) and not set.intersection(*side_keys.values())
        full = len(clean.name_key(mem[0]).split()) >= 2
        detail = ("Same name, one in each account → link them" if same
                  else "Same phone or email, different names → link them as one person")
        if same and clash:
            detail += ". Names match but the phones and emails differ: check they are one person"
        elif same and not full:
            detail += ". Only one name to go by: check they are one person"
        add("combine", mem[0]["name"] or "(no name)", detail, mem, same and full and not clash)
        in_combine |= {(c["side"], c["id"]) for c in mem}

    # different names sharing a phone or email: the owner decides (households, a business and its staff)
    person_of = {(c["side"], c["id"]): p for p in rep["people"] for c in p["members"]}
    for s in rep["shared_info"]:
        mem = s["contacts"]
        if any((c["side"], c["id"]) in in_combine for c in mem):
            continue
        people, seen_keys = [], set()
        for c in mem:                                    # each person with all their copies (both accounts)
            p = person_of[(c["side"], c["id"])]
            if p["key"] not in seen_keys:
                seen_keys.add(p["key"])
                people.append({"name": p["name"] or "(no name)",
                               "members": [{"side": x["side"], "id": x["id"], "name": x["name"]} for x in p["members"]]})
        if store.q("SELECT 1 FROM shared_ok WHERE kind=? AND value=? AND people=?",
                   (s["kind"], s["value"], _people_key(p["name"] for p in people))):
            continue                                     # the owner already said this is right
        shown = clean.pretty_phone(s["value"]) if s["kind"] == "phone" else s["value"]
        all_members = [x for p in people for x in p["members"]]
        add("shared", " / ".join(p["name"] for p in people),
            f"Same {s['kind']} {shown} on different names: keep them separate, remove it from some of them, "
            "or combine them into one contact.",
            [dict(x, id=x["id"]) for x in all_members], False, kind_of=s["kind"], value=s["value"], shown=shown,
            people=people)
        in_combine |= {(x["side"], x["id"]) for x in all_members}

    # copy: one side only, not part of any combine
    for p in rep["people"]:
        if (p["ms"] == 0 or p["google"] == 0) and not any((c["side"], c["id"]) in in_combine for c in p["members"]):
            c = p["members"][0]
            if len(p["members"]) == 1:
                rec = tidy(c, region)[0]
                holds = [x["value"] for x in rec.get("phones") or []] + list(rec.get("emails") or []) \
                    + [model.addr_line(a) for a in rec.get("addr") or []]
                detail, tick = f"Only in {LABEL[c['side']]} → copy to {LABEL[sync.OTHER[c['side']]]}", True
                # one-way mode: a Microsoft contact the sync has already seen was deleted in Google on purpose
                if sync.one_way() and c["side"] == "microsoft" and c["id"] in set(sync.meta("oneway_unlinked", []) or []):
                    detail, tick = detail + ". It was deleted in Google earlier: copy it again only if you want it back", False
                add("copy", c["name"] or "(no name)", detail, [c], tick, makes=holds)

    # tidy: every contact that needs a fix. Tidy runs first; combine and copy re-read afterwards.
    def whole(c):                     # every copy of this person (both accounts), for "delete this contact"
        p = person_of.get((c["side"], c["id"]))
        return [{"side": x["side"], "id": x["id"], "name": x["name"]}
                for x in (p["members"] if p else [c]) if _same_for_delete(c, x)]
    def pkey(c):
        p = person_of.get((c["side"], c["id"]))
        return p["key"] if p else f"{c['side']}:{c['id']}"
    for c in contacts:
        rec, reasons, notes = tidy(c, region)
        if reasons:
            p = person_of.get((c["side"], c["id"]))
            add("tidy", (p and p["name"]) or c["name"] or "(no name)", "; ".join(reasons), [c], True,
                side=c["side"], person=whole(c), pkey=pkey(c), changes=changes(c, rec, region))
        elif notes:
            add("tidy", c["name"] or "(no name)", "; ".join(notes) + " — nothing to change", [c], False,
                side=c["side"], noop=True)

    # addresses: one item per person per address (both copies, when they hold the same address)
    lookup = bool(store.load_settings().get("address_lookup", True))
    osm_lookup = bool(store.load_settings().get("osm_lookup", True))
    n_people = len(rep["people"])
    zip_city = addr.zip_cities([a for c in contacts for a in c.get("addr") or []])
    city_zip = addr.city_zips([a for c in contacts for a in c.get("addr") or []])
    for n_done, p in enumerate(rep["people"], 1):
        if n_done % 10 == 1:
            say(f"Checking addresses ({n_done} of {n_people} people)")
        groups = []        # one per place, whatever its type: the same street in another town is another place
        for c in p["members"]:
            for a in c.get("addr") or []:
                k = _street_key(a) or f"(no street) {a.get('type')}"
                g = next((g for g in groups if g["key"] == k and _no_clash(g["addr"], a)), None)
                if g is None:
                    g = {"key": k, "addr": a, "members": []}
                    groups.append(g)
                if (g["addr"].get("type") or "other") == "other" and (a.get("type") or "other") != "other":
                    g["addr"] = a                                    # show Work/Home over Other
                if all(m is not c for m in g["members"]):      # a contact listing it twice counts once
                    g["members"].append(c)
        rows = {}          # fixed address -> one row, even when the copies typed it differently
        for n_g, g in enumerate(groups):
            skey, a = g["key"], g["addr"]
            after, how, confident = addr.fix(a, lookup=lookup, zip_city=zip_city, city_zip=city_zip,
                                             osm_lookup=lookup and osm_lookup)
            changed = any((after.get(x) or "") != (a.get(x) or "") for x in ("street", "city", "region", "postal", "country"))
            missing = [x for x in ("street", "city", "region", "postal") if not (after.get(x) or "").strip()]
            if not changed:                          # nothing found to fix: not worth a row (Brad 2026-11-17)
                continue
            detail = "; ".join(how) if how else ""
            if missing:
                detail += ("; " if detail else "") + "still missing " + ", ".join(
                    {"street": "street", "city": "city", "region": "state", "postal": "ZIP"}[x] for x in missing)
            fixed = (_street_key(after), (after.get("city") or "").strip().lower(), (after.get("postal") or "")[:5])
            row = rows.get(fixed) if fixed[0] and not missing else None
            if row is None:
                rows[fixed if fixed[0] and not missing else ("", skey, n_g)] = {
                    "a": a, "after": after, "detail": detail, "members": list(g["members"]),
                    "ok": bool(changed and confident), "keys": [skey], "also": []}
                continue
            row["keys"].append(skey)
            row["also"].append(model.addr_line(a))
            row["ok"] = row["ok"] and bool(changed and confident)
            row["members"] += [m for m in g["members"] if all(m is not x for x in row["members"])]
            if (row["a"].get("type") or "other") == "other" and (a.get("type") or "other") != "other":
                row["a"] = a
        for row in rows.values():
            a, detail = row["a"], row["detail"]
            if row["also"]:
                detail += ("; " if detail else "") + "also written as: " + " | ".join(row["also"])
            add("address", p["name"] or "(no name)", detail, row["members"], row["ok"],
                addr_type=a.get("type"), pkey=p["key"], street_key=row["keys"][0], street_keys=row["keys"],
                before=a, after=row["after"],
                person=[{"side": c["side"], "id": c["id"], "name": c["name"]} for c in p["members"]])

    # match: linked copies that differ (after tidying): each gets what only the other has, nothing removed
    for ms_id, g_id in sync.link_pairs():
        a, b = by_id.get(("microsoft", ms_id)), by_id.get(("google", g_id))
        if not a or not b:
            continue                         # a read-only work contact, or gone
        adds, noroom = match_adds(tidy(a, region)[0], tidy(b, region)[0], region)
        if not (adds["microsoft"] or adds["google"]):
            continue
        p = person_of.get(("google", g_id)) or person_of.get(("microsoft", ms_id))
        detail = "; ".join(f"{LABEL[s]} gets " + ", ".join(x["after"][4:] for x in adds[s]) for s in sync.SIDES if adds[s])
        # a link from before 0.18.0 may join two people (same phone, same first name): not ticked then
        one = clean.same_person_name(a, b)
        if not one:
            detail = (f"Names differ ({a['name'] or 'no name'} / {b['name'] or 'no name'}): check these are one person "
                      "before ticking. ") + detail
        add("match", (p and p["name"]) or b["name"] or a["name"] or "(no name)", detail, [a, b], one,
            pkey=pkey(b), person=whole(b), adds=adds, noroom=noroom)

    # labels
    groups = {name: rn for rn, name in names.items()}
    if "Imported on 9/6" in groups:
        n = sum(1 for c in contacts if "Imported on 9/6" in c["groups"])
        add("label", "Imported on 9/6", f"Delete this Google label ({n} contacts keep everything else)", [], True,
            group=groups["Imported on 9/6"])
    if "Cal-Com" in groups:
        # only the linked Outlook copies that don't have the category yet
        ms_of = {g: m for m, g in sync.link_pairs()}
        todo = [c for c in contacts if c["side"] == "google" and "Cal-Com" in c["groups"] and ms_of.get(c["id"])
                and "Cal-Com" not in (data["microsoft"].get(ms_of[c["id"]], {}).get("categories") or [])]
        if todo:
            add("category", "Cal-Com", f"Give {len(todo)} Outlook copies of Google “Cal-Com” contacts the Outlook "
                "category “Cal-Com”", [], True, group=groups["Cal-Com"], category="Cal-Com")
    items = [i for i in items if not i.get("noop")]
    # tidy + address of one person sit together (one card on the page); tidy before address for each
    section = lambda k: ORDER.index("tidy" if k in ("address", "match") else k)
    for n, i in enumerate(sorted(items, key=lambda i: (section(i["kind"]), (i["title"] or "").lower(),
                                                       i.get("pkey") or "", ORDER.index(i["kind"]))), 1):
        i["id"] = n
    # each contact's last-changed stamp as it was read now: Apply leaves a row alone when its contact changed since
    for i in items:
        for m in (i.get("members") or []) + (i.get("person") or []):
            c = by_id.get((m["side"], m["id"]))
            if c is not None:
                m["upd"] = c.get("updated") or ""
    plan = {"created": time.time(), "items": sorted(items, key=lambda i: i["id"]), "readonly": len(ro),
            "ro_ids": sorted([s, i] for s, i in ro), "layout": PLAN_LAYOUT,
            "counts": {k: sum(1 for i in items if i["kind"] == k) for k in ORDER}}
    pid = store.x("INSERT INTO cleanup_plans(created, plan) VALUES(?,?)", (plan["created"], json.dumps(plan)))
    plan["plan_id"] = pid
    return plan


def latest_plan():
    row = (store.q("SELECT * FROM cleanup_plans ORDER BY id DESC LIMIT 1") or [None])[0]
    if not row:
        return None
    plan = json.loads(row["plan"])
    plan.update(plan_id=row["id"], applied=row["applied"], result=json.loads(row["result"] or "null"))
    return plan


# ---------- apply ----------

def choices_from_form(plan_id, f, form_all):
    """Read the Cleanup page's form: ticked items, each shared group's choice, and the name boxes."""
    row = (store.q("SELECT plan FROM cleanup_plans WHERE id=?", (plan_id,)) or [None])[0]
    if not row:
        return {}
    items = {i["id"]: i for i in json.loads(row["plan"])["items"]}
    ticked = {int(x) for x in form_all("item") if str(x).isdigit()}
    out = {}
    # one card per person (tidy + address): ticked, then "make these changes" / "leave it" / "delete"
    cards = {str(c[0]["id"]): c for c in fix_cards(sorted(items.values(), key=lambda i: i["id"]))}
    for key in form_all("fix"):
        card = cards.get(str(key))
        if not card:
            continue
        do = f(f"fix_{key}_do") or "fix"
        if do == "leave":
            continue
        if do == "delete_contact":
            out[card[0]["id"]] = {"mode": "delete_contact"}
            continue
        for i in card:
            n = i["id"]
            if i["kind"] in ("tidy", "match"):
                out[n] = True
                continue
            a_do = f(f"addr_{n}_do") or ("fix" if i["default"] else "keep")
            if a_do == "remove":
                out[n] = {"mode": "remove"}
            elif a_do == "fix":
                fields = {k: (f(f"addr_{n}_{k}") or "").replace("\r\n", "\n").strip()
                          for k in ("street", "city", "region", "postal", "country")}
                out[n] = {"mode": "address", "fields": fields} if any(fields.values()) else True
    for n, i in items.items():
        name = {k: (f(f"{k}_{n}") or "").strip() for k in ("given", "middle", "family", "company")}
        name = name if any(name.values()) else None
        if i["kind"] == "shared":
            mode = f(f"shared_{n}")
            if mode == "combine":
                out[n] = {"mode": "combine", "name": name}
            elif mode == "ok":
                out[n] = {"mode": "ok"}
            elif mode == "strip":
                people = sorted({int(x) for x in form_all(f"strip_{n}") if str(x).isdigit()
                                 and int(x) < len(i.get("people") or [])})
                if people:
                    out[n] = {"mode": "strip", "people": people}
        elif n in ticked and n not in out:
            if i["kind"] == "combine":
                out[n] = {"mode": "combine", "name": name}
            elif i["kind"] in ("address", "tidy") and f(f"{'addr' if i['kind'] == 'address' else 'tidy'}_{n}_do") \
                    == "delete_contact":
                out[n] = {"mode": "delete_contact"}
            elif i["kind"] == "address" and (f(f"addr_{n}_remove") or f(f"addr_{n}_do") == "remove"):
                out[n] = {"mode": "remove"}
            elif i["kind"] == "address":
                fields = {k: (f(f"addr_{n}_{k}") or "").replace("\r\n", "\n").strip()
                          for k in ("street", "city", "region", "postal", "country")}
                out[n] = {"mode": "address", "fields": fields} if any(fields.values()) else True
            else:
                out[n] = True
    return out


def _choices(selected):
    """{item id: choice}. A plain list of ids means "do them"; a shared item takes
    {"mode": "combine"} or {"mode": "strip", "people": [index, ...]}."""
    return dict(selected) if isinstance(selected, dict) else {x: True for x in selected}


def start_apply(plan_id, selected, backup_runner=None):
    with _lock:
        if state["running"]:
            return False
        state.update(running=True, step="Starting", done=0, total=len(selected), log=[], plan_id=plan_id, now={})
    threading.Thread(target=_apply, args=(plan_id, _choices(selected), backup_runner), daemon=True).start()
    return True


def _say(line):
    state["log"].append(line)
    log.info(line)


def _groups(items):
    """Items joined when they share any contact (members, or the whole person for a delete), in plan order."""
    parent = list(range(len(items)))

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    owner = {}
    for n, i in enumerate(items):
        for m in (i.get("members") or []) + (i.get("person") or []):
            k = (m["side"], m["id"])
            if k in owner:
                parent[root(n)] = root(owner[k])
            else:
                owner[k] = n
    out = {}
    for n, i in enumerate(items):
        out.setdefault(root(n), []).append(i)
    return list(out.values())


def _backup_affected(items):
    """Before changing anything, save a copy of just the contacts these items touch (a small backup on the
    Backups page), not the whole accounts. Every change also keeps its own before-copy in the history,
    and deletes go to the recycle bin with their photos."""
    import backup
    who = {(m["side"], m["id"]): m for i in items for m in (i.get("members") or []) + (i.get("person") or [])}
    state["step"] = f"Saving a copy of the {len(who)} contacts being changed"
    _say(f"Saving a copy of the {len(who)} contacts being changed (Backups page)")

    def get(m):
        try:
            return m["side"], *writer._fresh(m)
        except Exception:
            return None                                  # already gone: nothing to keep
    got = [g for g in par.run_all(get, list(who.values())) if g]
    if who and not got:
        raise RuntimeError("Couldn't read the contacts to back them up, so nothing was changed.")
    name = backup.save([raw for s, raw, _ in got if s == "microsoft"], [raw for s, raw, _ in got if s == "google"],
                       [c for _, _, c in got], extra={"reason": "before cleanup", "contacts": len(got)})
    _say(f"Saved {len(got)} contacts to backup {name}; now making the changes")


def read_only(item, ro):
    """An item that would change a contact of the read-only work account (ro = worksync.read_only_ids())."""
    return any((m["side"], m["id"]) in ro for m in item.get("members") or [])


def _apply(plan_id, selected, backup_runner):
    selected = _choices(selected)
    region = store.load_settings().get("default_region", "US")
    ok = failed = skipped = 0
    began = False                   # only a plan whose rows were tried counts as applied
    writer.busy["cleanup"] = True                    # sync runs skip while this is set
    try:
        ro = worksync.read_only_ids()                # read-only work contacts: never changed, even from an old plan
        if writer.mode() != "on":
            raise writer.Refused("Write mode must be “on” (Settings) to clean up real contacts.")
        plan_row = store.q("SELECT plan FROM cleanup_plans WHERE id=?", (plan_id,))
        stored = json.loads(plan_row[0]["plan"]) if plan_row else {}
        if stored.get("layout") != PLAN_LAYOUT:
            raise writer.Refused("This plan was made by an older version of the page. Nothing was changed: "
                                 "press “Rebuild the plan from the accounts now” and choose again.")
        ro |= {tuple(x) for x in stored.get("ro_ids") or []}   # incl. work-domain contacts found at build time
        waited = 0
        while writer.busy.get("sync") and waited < 900:   # a sync run already going: let it finish first
            state["step"] = "Waiting for a sync run to finish"
            time.sleep(2)
            waited += 2
        if writer.busy.get("sync"):
            raise RuntimeError("A sync run is still going after 15 minutes; nothing was changed. Try again later.")
        row = store.q("SELECT * FROM cleanup_plans WHERE id=?", (plan_id,))[0]
        if row["applied"]:
            raise writer.Refused("This plan was applied already. Nothing was changed: press “Rebuild the plan from "
                                 "the accounts now” to see what is left.")
        items = [dict(i, choice=selected[i["id"]]) for i in json.loads(row["plan"])["items"] if i["id"] in selected]
        if backup_runner is not None:
            _backup_affected(items)
        names = {}
        tally = threading.Lock()
        touched = set()                 # contacts this Apply changed: their new stamps are its own doing

        def unchanged(i):
            """Refused when a contact of this row was changed (by a sync run, or by hand) after the plan was built:
            the row would write what the plan saw over the newer details, or copy a contact a second time."""
            for m in (i.get("members") or []) + (i.get("person") or []):
                key = (m["side"], m["id"])
                if key in touched or "upd" not in m:
                    continue
                try:
                    _, c = _fresh(m)
                except Exception:
                    continue                # gone: each kind's own code says what that means
                if (c.get("updated") or "") != m["upd"]:
                    raise writer.Refused(f"{m.get('name') or 'this contact'} changed in {LABEL[m['side']]} after the "
                                         "plan was made; rebuild the plan to see it as it is now")

        def one(i):
            nonlocal ok, failed, skipped
            state["step"] = f"{i['kind']}: {i['title']}"
            state.setdefault("now", {})[i["id"]] = f"{WHAT.get(i['kind'], i['kind'])} {i['title']}"
            outcome = "skipped"
            try:
                if read_only(i, ro):
                    raise writer.Refused("copied from the work account, which is read only")
                if i["kind"] not in ("label", "category"):
                    unchanged(i)
                result = {"tidy": _do_tidy, "address": _do_address, "match": _do_match, "combine": _do_combine, "shared": _do_shared, "copy": _do_copy,
                          "label": _do_label, "category": _do_category}[i["kind"]](i, region, names)
                if result:
                    _say(f"✓ {i['title']}: {result}")
                    outcome = "ok"
                with tally:
                    touched.update((m["side"], m["id"]) for m in (i.get("members") or []) + (i.get("person") or []))
            except writer.Refused as e:
                _say(f"– {i['title']}: skipped ({e})")
            except Exception as e:
                log.exception("cleanup item failed")
                _say(f"✗ {i['title']}: failed ({e})"[:300])
                outcome = "failed"
            with tally:
                ok += outcome == "ok"
                failed += outcome == "failed"
                skipped += outcome == "skipped"
                state["done"] += 1
            state["now"].pop(i["id"], None)
            time.sleep(PAUSE)

        # items that touch the same contact run in order, in one worker; different people run at once
        per_contact = [i for i in items if i["kind"] not in ("label", "category")]
        began = True
        par.run_all(lambda grp: [one(i) for i in grp], _groups(per_contact))
        for i in items:                              # account-wide steps last, one at a time
            if i["kind"] in ("label", "category"):
                one(i)
    except Exception as e:
        _say(f"Stopped: {e}")
        failed += 1
    finally:
        try:
            store.x("UPDATE cleanup_plans SET applied=COALESCE(applied, ?), result=? WHERE id=?",
                    (time.time() if began else None, json.dumps({"ok": ok, "failed": failed, "skipped": skipped,
                                              "log": state["log"][-500:]}), plan_id))
        finally:                    # always, whatever the database does (a full disk left 0.17.0 looking busy)
            state.update(running=False, step="")
            writer.busy["cleanup"] = False


def _fresh(m):
    raw, c = writer._fresh(m)
    return raw, c


def _noted(text, warns):
    """The result line plus what the writer could not keep (Outlook holds 3 emails, one address of a kind...)."""
    warns = list(dict.fromkeys(w for w in warns or [] if w))
    return text + (". Note: " + "; ".join(warns) if text and warns else "")


def _linked_ids(m):
    col, other = ("ms_id", "g_id") if m["side"] == "microsoft" else ("g_id", "ms_id")
    return {lk["oid"] for lk in store.q(f"SELECT {other} AS oid FROM links WHERE {col}=?", (m["id"],)) if lk["oid"]}


def _same_for_delete(c, x):
    """Does contact x belong to the same person as c, for "delete this contact (every copy)"? The loose
    grouping of the report (shared phone or email and the first name) is not enough: Ann Smith and
    Ann Jones on one office number are two people. Only c itself, its sync-linked copy, or a contact with
    the same first and last name (any alphabet) counts."""
    if x["side"] == c["side"] and x["id"] == c["id"]:
        return True
    if x["side"] != c["side"] and x["id"] in _linked_ids(c):
        return True
    ka, kb = clean._strict_key(c), clean._strict_key(x)
    return bool(ka) and ka == kb


def _delete_person(item):
    """The whole person (every copy, both accounts) to the recycle bin; restorable from there."""
    own = item["members"][0]
    # plans built before 0.18.3 listed the loose group: check every entry again
    who = [m for m in (item.get("person") or item["members"]) if _same_for_delete(own, m)] or [own]
    alive = []
    for m in list(who):        # a row from an older plan lists one copy: add its linked copy in the other account
        col, other = ("ms_id", "g_id") if m["side"] == "microsoft" else ("g_id", "ms_id")
        for lk in store.q(f"SELECT {other} AS oid FROM links WHERE {col}=?", (m["id"],)):
            side = sync.OTHER[m["side"]]
            if lk["oid"] and not any(x["side"] == side and x["id"] == lk["oid"] for x in who):
                who.append({"side": side, "id": lk["oid"], "name": m.get("name", "")})
    for m in who:
        try:
            _fresh(m)
            alive.append(m)
        except Exception:
            continue                       # already gone (e.g. another row of this person deleted it)
    if not alive:
        return ""
    writer.delete(alive, note="cleanup: contact deleted")
    return f"contact deleted ({' and '.join(LABEL[m['side']] for m in alive)}), in the recycle bin"


def _do_tidy(item, region, _names):
    if isinstance(item.get("choice"), dict) and item["choice"].get("mode") == "delete_contact":
        return _delete_person(item)
    m = item["members"][0]
    raw, c = _fresh(m)
    rec, reasons, _ = tidy(c, region)
    if not reasons:
        return ""
    warns = writer.update([m], rec, action="cleanup", note="cleanup: " + "; ".join(reasons))
    return _noted(f"{LABEL[m['side']]}: " + (change_text(changes(c, rec, region)) or "; ".join(reasons)), warns)


def _do_match(item, region, _names):
    """Add to each linked copy what only the other one has, read fresh (after this person's tidy and address
    fixes ran). Nothing is removed."""
    if isinstance(item.get("choice"), dict) and item["choice"].get("mode") == "delete_contact":
        return _delete_person(item)
    got = {}
    for m in item["members"]:
        raw, c = _fresh(m)
        got[m["side"]] = (m, c)
    if set(got) != {"microsoft", "google"}:
        return ""
    adds, noroom = match_adds(model.editable(got["microsoft"][1]), model.editable(got["google"][1]), region)
    done, warns = [], []
    for side in sync.SIDES:
        if not adds[side]:
            continue
        m, c = got[side]
        warns += writer.update([m], _with_adds(model.editable(c), adds[side]), action="cleanup",
                               note="cleanup: copied over what only the other account had")
        done.append(f"{LABEL[side]}: " + "; ".join(x["after"] for x in adds[side]))
    if noroom:
        warns.append("no room in Outlook for " + ", ".join(noroom))
    return _noted(" · ".join(done), warns)


def _do_combine(item, region, _names):
    fresh = []
    for m in item["members"]:
        try:
            fresh.append((m, *_fresh(m)))
        except Exception:
            continue                                     # gone since the plan: combine the rest
    if not fresh:
        return ""
    rec = combine_recs([tidy(c, region)[0] for _, _, c in fresh], region)
    choice = item.get("choice") if isinstance(item.get("choice"), dict) else {}
    rec = apply_name(rec, choice.get("name"))                 # the name the owner picked or typed
    keepers, extra = {}, []
    for m, raw, c in sorted(fresh, key=lambda x: x[2].get("updated") or "", reverse=True):
        if m["side"] in keepers:
            extra.append(m)
        else:
            keepers[m["side"]] = m
    warns = writer.update(list(keepers.values()), rec, action="cleanup", note="cleanup: combined copies")
    for m in extra:
        writer.delete([m], note="cleanup: merged into another copy")
    if len(keepers) == 2:
        ms_raw, _ = _fresh(keepers["microsoft"])
        g_raw, _ = _fresh(keepers["google"])
        sync._new_link(ms_raw, g_raw)
    return _noted(f"combined {len(fresh)} copies" + (f", {len(extra)} sent to the recycle bin" if extra else "")
                  + (", linked for sync" if len(keepers) == 2 else ""), warns)


_street_key = addr.street_key          # one place, however it was typed


def _no_clash(a, b):
    """Two addresses with the same street are one place unless a filled-in city or ZIP disagrees."""
    ca, cb = (a.get("city") or "").strip().lower(), (b.get("city") or "").strip().lower()
    za, zb = (a.get("postal") or "").strip()[:5], (b.get("postal") or "").strip()[:5]
    return not (ca and cb and ca != cb) and not (za and zb and za != zb)


def _do_address(item, region, _names):
    """Write the (possibly edited) address to every copy that holds it."""
    choice = item.get("choice") if isinstance(item.get("choice"), dict) else {}
    fields = choice.get("fields") or item["after"]
    new = {k: (fields.get(k) or "").strip() for k in ("street", "city", "region", "postal", "country")}
    if new["region"]:
        new["region"] = addr.state_code(new["region"])
    if choice.get("mode") == "delete_contact":
        return _delete_person(item)
    done, warns = [], []
    for m in item["members"]:
        try:
            raw, c = _fresh(m)
        except Exception:
            continue
        rec = model.editable(c)
        same_type = [a for a in rec["addr"] if a.get("type") == item["addr_type"]]
        # every way this place was typed (older plans stored one plainer key)
        want = {_street_key({"street": k}) for k in item.get("street_keys") or [item["street_key"]]}
        # the same street in another town (a filled-in city or ZIP that disagrees) is another place: left alone
        near = lambda a: _no_clash(a, item.get("before") or {}) or _no_clash(a, item.get("after") or {})
        targets = [a for a in rec["addr"] if _street_key(a) in want and near(a)]
        if not targets and len(same_type) == 1 and near(same_type[0]):
            targets = same_type
        if not targets:
            continue
        if choice.get("mode") == "remove":             # the owner chose to delete this address
            rec["addr"] = [a for a in rec["addr"] if all(a is not x for x in targets)]
            warns += writer.update([m], rec, action="cleanup", note="cleanup: address removed")
            done.append(LABEL[m["side"]])
            continue
        keep, extra = targets[0], targets[1:]          # once fixed they'd be the same address: keep one
        if not extra and all((keep.get(k) or "").strip() == new[k] for k in new):
            continue
        keep.update(new)
        rec["addr"] = [a for a in rec["addr"] if all(a is not x for x in extra)]
        warns += writer.update([m], rec, action="cleanup", note="cleanup: address fixed")
        done.append(LABEL[m["side"]])
    if choice.get("mode") == "remove":
        return _noted(f"address removed from {' and '.join(done)}" if done else "", warns)
    return _noted(f"address updated in {' and '.join(done)}" if done else "", warns)


def _do_shared(item, region, names):
    """Different names on one phone/email: combine them, or remove it from the chosen people."""
    choice = item.get("choice") if isinstance(item.get("choice"), dict) else {}
    if choice.get("mode") == "combine":
        return _do_combine(item, region, names)
    if choice.get("mode") == "ok":
        return _do_shared_ok(item, region)
    if choice.get("mode") != "strip" or not choice.get("people"):
        return ""
    done, warns = [], []
    for idx in choice["people"]:
        person = item["people"][idx]
        for m in person["members"]:
            try:
                raw, c = _fresh(m)
            except Exception:
                continue
            rec = model.editable(c)         # only the shared value changes, nothing the row didn't show
            if item["kind_of"] == "phone":
                keep = [p for p in rec["phones"] if clean.norm_phone(p["value"], region)[0] != item["value"]]
                if len(keep) == len(rec["phones"]):
                    continue
                rec["phones"] = keep
            else:
                keep = [e for e in rec["emails"] if e.strip().lower() != item["value"]]
                if len(keep) == len(rec["emails"]):
                    continue
                rec["emails"] = keep
            warns += writer.update([m], rec, action="cleanup",
                                   note=f"cleanup: removed shared {item['kind_of']} {item['shown']}")
        done.append(person["name"])
    return _noted(f"removed {item['shown']} from {', '.join(done)}" if done else "", warns)


def _do_shared_ok(item, region):
    """The owner says the shared phone/email is right (married couple, household): remember it so it isn't
    asked again, and label a shared phone Home on every copy."""
    relabelled, warns = 0, []
    if item["kind_of"] == "phone":
        for m in item["members"]:
            try:
                raw, c = _fresh(m)
            except Exception:
                continue
            rec = model.editable(c)
            hit = [p for p in rec["phones"] if clean.norm_phone(p["value"], region)[0] == item["value"]
                   and p.get("type") != "home"]
            if not hit:
                continue
            for p in hit:
                p["type"] = "home"
            warns += writer.update([m], rec, action="cleanup", note=f"cleanup: {item['shown']} labelled Home (shared)")
            relabelled += 1
    store.x("INSERT OR REPLACE INTO shared_ok(kind, value, people, ts) VALUES(?,?,?,?)",
            (item["kind_of"], item["value"], _people_key(p["name"] for p in item["people"]), time.time()))
    return _noted(f"kept {item['shown']} as shared" + (f", labelled Home on {relabelled} copies" if relabelled else "")
                  + "; won't be asked again", warns)


def _do_copy(item, region, _names):
    m = item["members"][0]
    col = "ms_id" if m["side"] == "microsoft" else "g_id"
    if store.q(f"SELECT 1 FROM links WHERE {col}=?", (m["id"],)):
        raise writer.Refused("already copied and linked since the plan was made")
    raw, c = _fresh(m)
    rec, _, _ = tidy(c, region)
    other = sync.OTHER[m["side"]]
    warns = []
    if tidy(c, region)[1]:                               # tidy the original too, so both match
        warns += writer.update([m], rec, action="cleanup", note="cleanup: tidy before copying")
        raw, c = _fresh(m)
    ids, made_warns = writer.create(rec, sides=(other,), action="cleanup", note=f"cleanup: copied from {LABEL[m['side']]}")
    made, _ = _fresh({"side": other, "id": ids[other]})
    pair = {m["side"]: raw, other: made}
    sync._new_link(pair["microsoft"], pair["google"])
    return _noted(f"copied to {LABEL[other]} and linked", warns + [f"{LABEL[other]}: {w}" for w in made_warns])


def _do_label(item, region, _names):
    writer.delete_label(item["group"], item["title"])
    return "label deleted (its contacts are unchanged)"


def _do_category(item, region, _names):
    members = google.group_members(item["group"])
    n = 0
    for rn in members:
        lk = (store.q("SELECT ms_id FROM links WHERE g_id=?", (rn,)) or [None])[0]
        if not lk or not lk["ms_id"]:
            continue
        raw, c = _fresh({"side": "microsoft", "id": lk["ms_id"]})
        cats = list(raw.get("categories") or [])
        if item["category"] in cats:
            continue
        writer.patch_graph(lk["ms_id"], {"categories": cats + [item["category"]]}, c["name"],
                           note=f"cleanup: category {item['category']}")
        n += 1
        time.sleep(PAUSE / 2)
    return f"category added to {n} Outlook contacts"


def start_plan():
    """Build the plan in the background (address lookups can take a minute or two)."""
    with _lock:
        if state["building"] or state["running"]:
            return False
        state.update(building=True, build_step="Starting", build_error="")

    def work():
        try:
            build_plan(progress=lambda text: state.update(build_step=text))
        except Exception as e:
            log.exception("building the cleanup plan failed")
            state["build_error"] = str(e)[:300]
        finally:
            state.update(building=False, build_step="")
    threading.Thread(target=work, daemon=True).start()
    return True
