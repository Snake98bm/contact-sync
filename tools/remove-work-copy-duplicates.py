"""Remove the duplicate Google contacts that 0.16.0 made when several work-account copies ran at once.

A duplicate = a Google contact that the work copy created ("work account: new contact" in the history)
and that is NOT linked to anything (not in work_links, not in links). The one linked copy per person stays.
Nothing else is touched; the work account and Microsoft 365 are never written.

Dry run (counts only):  docker exec -i -u app contact-sync python - < tools/remove-work-copy-duplicates.py
Delete:                 docker exec -i -u app contact-sync python - --go < tools/remove-work-copy-duplicates.py
Deleted contacts stay in Google's trash for 30 days; each delete is also recorded in the history (versions).
"""
import json, sqlite3, sys, time
sys.path.insert(0, "/app")
import google, net, store, writer

GO = "--go" in sys.argv
db = sqlite3.connect("file:/data/contact-sync.db?mode=ro", uri=True)
created = {r[0] for r in db.execute("SELECT cid FROM versions WHERE side='google' AND note='work account: new contact'")}
keep = {r[0] for r in db.execute("SELECT g_id FROM work_links")} | {r[0] for r in db.execute("SELECT g_id FROM links")}
people, _ = google.fetch_all()
orphans = [p for p in people if p["resourceName"] in created and p["resourceName"] not in keep]
print(f"google contacts: {len(people)} | created by the work copy: {sum(p['resourceName'] in created for p in people)} "
      f"| linked and kept: {sum(p['resourceName'] in keep for p in people)} | duplicates to remove: {len(orphans)}")
if not GO:
    print("dry run: nothing deleted (add --go to delete)")
    sys.exit(0)
if writer.mode() != "on":
    sys.exit("write mode is not on: nothing deleted")
done = failed = 0
for i, p in enumerate(orphans, 1):
    rn = p["resourceName"]
    name = (p.get("names") or [{}])[0].get("displayName") or "(no name)"
    try:
        with net.writes_allowed():
            google.delete_person(rn)
        store.x("INSERT INTO versions(ts, side, cid, name, action, before, note) VALUES(?,?,?,?,?,?,?)",
                (time.time(), "google", rn, name, "delete", json.dumps(p),
                 "duplicate removed: extra copy made by parallel work-account runs (0.16.0)"))
        done += 1
    except Exception as e:
        failed += 1
        print(f"failed {rn}: {str(e)[:120]}")
    if i % 100 == 0:
        print(f"{i}/{len(orphans)} done, {failed} failed")
    time.sleep(0.4)
print(f"deleted {done}, failed {failed}")
