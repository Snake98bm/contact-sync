# READ-ONLY export for the cleanup review (Dec 14 2026). Run inside the contact-sync container as user app:
#   docker exec -i -u app contact-sync python - < export.py > cs-export.json
# Opens the database read-only, changes nothing, makes no API calls.
import json, os, sqlite3, gzip, base64
D = os.environ.get("DATA_DIR", "/data")
db = sqlite3.connect(f"file:{D}/contact-sync.db?mode=ro", uri=True)
db.row_factory = sqlite3.Row
q = lambda sql, a=(): [dict(r) for r in db.execute(sql, a)]
tables = {r["name"] for r in q("SELECT name FROM sqlite_master WHERE type='table'")}
out = {"tables": sorted(tables)}
out["plan"] = q("SELECT id, created, applied, plan, result FROM cleanup_plans ORDER BY id DESC LIMIT 1")
out["plans"] = q("SELECT id, created, applied FROM cleanup_plans ORDER BY id")
out["work_links"] = q("SELECT work_id, g_id, name, created, synced FROM work_links") if "work_links" in tables else []
out["links"] = q("SELECT ms_id, g_id, name FROM links")
out["cleanup_versions"] = q("SELECT id, ts, side, cid, name, action, note FROM versions WHERE action='cleanup' "
                            "OR note LIKE 'cleanup%' ORDER BY id")
out["work_runs"] = q("SELECT id, started, finished, linked, created, linked_new, error FROM work_runs ORDER BY id DESC LIMIT 5") \
    if "work_runs" in tables else []
try:
    t = json.load(open(f"{D}/tokens.json"))
    out["work_account"] = (t.get("microsoft_work") or {}).get("account")
except Exception as e:
    out["work_account"] = f"? {e}"
try:
    out["settings"] = {k: v for k, v in json.load(open(f"{D}/settings.json")).items() if "key" not in k.lower()
                       and "secret" not in k.lower() and "pass" not in k.lower()}
except Exception as e:
    out["settings"] = f"? {e}"
bdir = f"{D}/backups"
full = []
for name in sorted(os.listdir(bdir), reverse=True):
    try:
        info = json.load(open(f"{bdir}/{name}/info.json"))
    except Exception:
        info = {}
    if info.get("reason") != "before cleanup" and os.path.exists(f"{bdir}/{name}/google.json.gz"):
        full.append(name)
        break
out["backup"] = full[0] if full else None
if full:
    for side in ("microsoft", "google"):
        with gzip.open(f"{bdir}/{full[0]}/{side}.json.gz", "rt") as f:
            out["raw_" + side] = json.load(f)
print(json.dumps(out, default=str))
