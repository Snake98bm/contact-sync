"""Offline review of the live cleanup plan (read-only). Run on Buildbox from a contact-sync checkout of main:
   python3 review.py cs-export.json > review.txt
Uses a temp DATA_DIR: nothing touches the live server or any account. Prints a text report."""
import collections, json, os, sys, tempfile
os.environ["DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(os.getcwd(), "app"))
E = json.load(open(sys.argv[1], encoding="utf-8"))
import store, sync, writer, cleanup, worksync, addr, msgraph, google, clean, model  # noqa
store.init(); writer.init(); sync.init(); cleanup.init(); worksync.init()
s = store.load_settings(); s.update(address_lookup=False, osm_lookup=False)
if isinstance(E.get("settings"), dict):
    s.update({k: v for k, v in E["settings"].items() if k in s and k not in ("address_lookup", "osm_lookup")})
store.save_settings(s)
rm, rg = E["raw_microsoft"], E["raw_google"]
msgraph.fetch_all = lambda: (rm["contacts"], rm.get("folders") or [])
google.fetch_all = lambda: (rg["people"], rg.get("groups") or [])
for l in E["links"]:
    store.x("INSERT INTO links(ms_id, g_id, name) VALUES(?,?,?)", (l["ms_id"], l["g_id"], l["name"]))
for w in E["work_links"]:
    store.x("INSERT INTO work_links(work_id, g_id, name, created, synced) VALUES(?,?,?,?,?)",
            (w["work_id"], w["g_id"], w["name"], w["created"], w["synced"]))
acct = E.get("work_account") or ""
dom = acct.rsplit("@", 1)[-1].lower() if "@" in acct else ""
worksync.work_domain = lambda: dom
P = print
data, _, names = sync._fetch()
contacts = [sync.common(sd, raw, names) for sd in sync.SIDES for raw in data[sd].values()]
byid = {(c["side"], c["id"]): c for c in contacts}
P(f"backup {E.get('backup')}; M365 {len(data['microsoft'])}, Google {len(data['google'])}; links {len(E['links'])}; "
  f"work links {len(E['work_links'])} (created {sum(1 for w in E['work_links'] if w['created'])}); work domain '{dom}'")
wl = {w["g_id"]: w for w in E["work_links"]}
old_ro = worksync.copied_ids()
new_ro = worksync.read_only_ids(contacts)
P(f"read-only: 0.16.2 rule {len(old_ro)}, 0.17.0 rule {len(new_ro)}")

# ---- 1. the live plan (what Brad sees now)
plan = json.loads(E["plan"][0]["plan"]) if E["plan"] else {"items": []}
P(f"\n== LIVE PLAN id {E['plan'][0]['id'] if E['plan'] else '-'}: " +
  ", ".join(f"{k} {n}" for k, n in collections.Counter(i["kind"] for i in plan["items"]).items()))
hit = [i for i in plan["items"] if any((m["side"], m["id"]) in new_ro for m in i.get("members") or [])]
P(f"\n-- items that touch WORK contacts (0.17.0 leaves these out): {len(hit)}")
for i in hit:
    why = []
    for m in i["members"]:
        k = (m["side"], m["id"])
        if k not in new_ro:
            continue
        g = m["id"] if m["side"] == "google" else next((l["g_id"] for l in E["links"] if l["ms_id"] == m["id"]), None)
        if g in wl:
            why.append(f"{m['side']} work-linked created={wl[g]['created']}")
        else:
            c = byid.get(k)
            why.append(f"{m['side']} work-domain email" if c and any(dom and e.lower().endswith('@' + dom) for e in c["emails"])
                       else f"{m['side']} linked copy of a work contact")
    P(f"  [{i['kind']}] {i['title']}: {i.get('detail','')[:90]} | {'; '.join(sorted(set(why)))}")

# ---- 2. were work contacts already changed by a cleanup?
P("\n-- cleanup changes already made (versions table):", len(E["cleanup_versions"]))
wk = [v for v in E["cleanup_versions"] if (v["side"], v["cid"]) in new_ro]
P(f"   of those on contacts that are work contacts now: {len(wk)}")
for v in wk[:40]:
    P(f"   {v['ts']} {v['side']} {v['name']}: {v['note']}")

# ---- 3. new plan with 0.17.0 code (address lookups off, so address rows are fewer than live)
new = cleanup.build_plan()
cards = cleanup.fix_cards(new["items"])
P(f"\n== NEW PLAN (0.17.0, offline, no address lookups): {len(cards)} person cards; " +
  ", ".join(f"{k} {n}" for k, n in new["counts"].items() if n) + f"; work left out {new['readonly']}")
# risky patterns
fieldc = collections.Counter(x["field"] for i in new["items"] if i["kind"] == "tidy" for x in i.get("changes") or [])
P("tidy change lines by field:", dict(fieldc))
P("\n-- phone changes that are NOT a plain +1 US reformat (check these):")
for i in new["items"]:
    for x in i.get("changes") or []:
        if x["field"] == "Phone" and x["before"] and not x["after"].startswith("+1 (") and not x["after"].startswith("removed"):
            P(f"  {i['title']} [{i['members'][0]['side']}]: {x['before']} -> {x['after']}")
P("\n-- phones made +1 from numbers that had no area code or look foreign:")
for i in new["items"]:
    for x in i.get("changes") or []:
        if x["field"] == "Phone" and x["before"]:
            d = "".join(ch for ch in x["before"] if ch.isdigit())
            if len(d) < 10 or (x["before"].strip().startswith("+") and not x["before"].strip().startswith("+1")) \
                    or (len(d) > 11 and "x" not in x["before"].lower()):
                P(f"  {i['title']} [{i['members'][0]['side']}]: {x['before']} -> {x['after']}")
P("\n-- names changed other than Last, First order:")
for i in new["items"]:
    for x in i.get("changes") or []:
        if x["field"] in ("Name", "Company", "Job title") and not ("," in x["before"] and sorted(x["before"].replace(",", "").split()) == sorted(x["after"].split())):
            P(f"  {i['title']} [{i['members'][0]['side']}]: {x['field']} {x['before']!r} -> {x['after']!r}")
P("\n-- notes blocks removed where the block held an address/phone/email NOT in the contact's fields:")
for i in new["items"]:
    if i["kind"] != "tidy" or not any(x["field"] == "Notes" for x in i.get("changes") or []):
        continue
    c = byid.get((i["members"][0]["side"], i["members"][0]["id"]))
    own, block = clean.split_import_block(c.get("notes") or "")
    have = " ".join([p["value"] for p in c["phones"]] + c["emails"] + [model.addr_line(a) for a in c["addr"]]).lower()
    digits = "".join(ch for ch in have if ch.isdigit())
    lost = []
    for ln in block.splitlines():
        if ":" not in ln:
            continue
        k, v = [t.strip() for t in ln.split(":", 1)]
        if not v or k.lower().startswith(("contact imported", "id", "created", "modified")):
            continue
        vd = "".join(ch for ch in v if ch.isdigit())
        if ("@" in v and v.lower() not in have) or (len(vd) >= 7 and vd[-7:] not in digits):
            lost.append(f"{k}: {v}")
    if lost:
        P(f"  {i['title']} [{i['members'][0]['side']}]: " + " | ".join(lost)[:200])
P("\n-- combine items whose names differ (start unticked):")
for i in new["items"]:
    if i["kind"] == "combine" and not i["default"]:
        P(f"  {i['title']}: {', '.join(sorted({m['name'] for m in i['members']}))} | {i['detail']}")
P("\n-- combines: result sizes (many phones/emails = maybe two people):")
for i in new["items"]:
    r = i.get("result") or {}
    if i["kind"] != "combine":
        continue
    if len(r.get("phones", [])) > 3 or len(r.get("emails", [])) > 3 or len(i["members"]) > 3:
        P(f"  {i['title']}: {len(i['members'])} copies, {len(r.get('phones', []))} phones, {len(r.get('emails', []))} emails")
P("\n-- copy items (created in the other account):")
for i in new["items"]:
    if i["kind"] == "copy":
        P(f"  {i['title']}: {i['detail']}")
P("\n-- shared numbers/emails:")
for i in new["items"]:
    if i["kind"] == "shared":
        P(f"  {i.get('shown')}: {i['title']}")
P("\n-- same name appearing on more than one card (possible missed combine):")
cn = collections.Counter(c[0]["title"].lower() for c in cards)
for n, k in cn.items():
    if k > 1:
        P(f"  {n} x{k}")
# ---- 4. live address review rows
P("\n== LIVE address rows that need review (from the live plan, with Census lookups):")
for i in plan["items"]:
    if i["kind"] == "address" and not i["default"]:
        b, a = i.get("before") or {}, i.get("after") or {}
        P(f"  {i['title']}: {model.addr_line(b)}  =>  {model.addr_line(a)} | {i['detail'][:160]}")
