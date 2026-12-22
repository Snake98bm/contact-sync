"""Paths, settings.json, the token file and the run history (SQLite)."""
import json
import logging
import os
import shutil
import sqlite3
import threading
import time

log = logging.getLogger("store")

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "contact-sync.db")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
TOKENS_PATH = os.path.join(DATA_DIR, "tokens.json")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")

DEFAULT_SETTINGS = {
    "backup_enabled": True,     # nightly backup + fresh report
    "backup_time": "02:30",     # local time (TZ)
    "keep_days": 30,            # backups older than this are deleted
    "default_region": "US",     # country code assumed for phone numbers without one
    "write_mode": "test",       # off / test (only "Contact-Sync Test..." contacts) / on
    "backup_photos": True,      # nightly backup also saves every contact photo (Outlook: one read per contact)
    "address_lookup": True,     # cleanup may look up missing ZIP/state/city with the US Census geocoder (Brad OK 2026-11-17)
    "osm_lookup": True,         # ...and, when the Census has no match, OpenStreetMap (Brad OK 2026-11-17)
    "sync_enabled": False,      # set by "Start syncing" on the Sync page
    "sync_minutes": 60,         # hourly
    "sync_max_deletes": 10,     # more deletes than this in one run wait for your OK
    "sync_max_creates": 25,     # more new contacts than this in one run wait for your OK (a lost database?)
    "workers": 10,              # sync and cleanup change this many contacts at the same time
}

_lock = threading.Lock()

# files that are there but could not be read: {path: error}. Their defaults are used, nothing old is deleted
# (backups are not pruned), and a page banner says so. The first save keeps the damaged file under another name.
DAMAGED = {}


def read_json(path):
    """The file's JSON, or None when it isn't there (a first start). A file that is there but unreadable is noted
    in DAMAGED and logged, and None is returned, so callers fall back to defaults without deleting anything."""
    try:
        with open(path) as f:
            obj = json.load(f)
        DAMAGED.pop(path, None)
        return obj
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        if path not in DAMAGED:
            log.error("%s could not be read (%s): using defaults until it is fixed; nothing is pruned meanwhile",
                      path, e)
        DAMAGED[path] = str(e)[:200]
        return None

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, started REAL, finished REAL, trigger TEXT,
  ms_count INTEGER, google_count INTEGER, folder TEXT, error TEXT);
"""


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


def init():
    with _lock, connect() as db:
        db.executescript(SCHEMA)


def q(sql, args=()):
    with _lock, connect() as db:
        return [dict(r) for r in db.execute(sql, args).fetchall()]


def x(sql, args=()):
    with _lock, connect() as db:
        return db.execute(sql, args).lastrowid


def write_private(path, obj, indent=2):
    """Write JSON so that a crash never leaves half a file: to a temporary file, flushed to disk, then moved into
    place. The previous copy stays as <name>.bak; a file that could not be read is kept as <name>.damaged-<time>."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if path in DAMAGED and os.path.exists(path):
        keep = f"{path}.damaged-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(path, keep)
        os.chmod(keep, 0o600)
        log.warning("kept the unreadable %s as %s before writing a new one", path, keep)
        DAMAGED.pop(path, None)
    elif os.path.exists(path):
        try:
            shutil.copy2(path, path + ".bak")
            os.chmod(path + ".bak", 0o600)
        except OSError:
            pass
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=indent)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


_write_private = write_private


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    got = read_json(SETTINGS_PATH)
    if isinstance(got, dict):
        s.update({k: v for k, v in got.items() if k in DEFAULT_SETTINGS})
    return s


def save_settings(s):
    _write_private(SETTINGS_PATH, s)


def load_tokens():
    got = read_json(TOKENS_PATH)
    return got if isinstance(got, dict) else {}


def save_token(provider, data):
    """provider = 'microsoft' or 'google'; data = token dict (None removes it)."""
    with _lock:
        t = load_tokens()
        if data is None:
            t.pop(provider, None)
        else:
            t[provider] = data
        _write_private(TOKENS_PATH, t)
