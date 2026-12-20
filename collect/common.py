"""Shared helpers for collectors. Stdlib only (no pip installs on this server)."""
import csv, datetime, gzip, json, os, urllib.request, zoneinfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
UA = "Mozilla/5.0 (X11; Linux x86_64) ai-tracking/0.1"
TODAY = datetime.datetime.now(zoneinfo.ZoneInfo("Europe/Berlin")).date().isoformat()


def fetch(url, headers=None, data=None, timeout=40):
    """GET (or POST if data) and return decoded text. Handles gzip."""
    h = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    h.update(headers or {})
    if isinstance(data, (dict, list)):
        data = json.dumps(data).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, headers=h, data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", "replace")


def fetch_json(url, **kw):
    return json.loads(fetch(url, **kw))


def save_raw(name, payload):
    """Keep the raw snapshot of today for audit/reparse."""
    d = os.path.join(DATA, "raw", TODAY)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name), "w") as f:
        f.write(payload if isinstance(payload, str) else json.dumps(payload))


def upsert_csv(name, fields, rows, key):
    """Merge rows into data/<name>.csv; rows with same key tuple are replaced."""
    path = os.path.join(DATA, name)
    existing = {}
    if os.path.exists(path):
        with open(path) as f:
            for r in csv.DictReader(f):
                existing[tuple(r[k] for k in key)] = r
    for r in rows:
        existing[tuple(str(r[k]) for k in key)] = {k: r.get(k, "") for k in fields}
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for k in sorted(existing):
            w.writerow(existing[k])
    return len(rows)
