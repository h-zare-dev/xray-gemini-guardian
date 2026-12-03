"""Independent VLESS profiles and explicit test scopes."""
from __future__ import annotations

import re
from dataclasses import dataclass
from .sources import MAX_TARGETS, fetch_subscription, parse_subscription, ports_from_spec, safe_source_label
from legacy.src.vless import outbound_from_url


@dataclass(frozen=True)
class ScopedTarget:
    name: str
    uri: str
    port: int
    source_key: str
    source_name: str
    source_revision: int = 0


def clean_name(value):
    value = value.strip()
    if not value or len(value) > 48 or any(ord(c) < 32 for c in value) or "://" in value:
        raise ValueError("نام باید ۱ تا ۴۸ نویسه و بدون لینک باشد.")
    return value


def validate_vless(value):
    try:
        if not value.startswith("vless://") or len(value) > 8192:
            raise ValueError()
        outbound_from_url(value)
    except (ValueError, TypeError, KeyError, OverflowError):
        raise ValueError("لینک VLESS معتبر نیست.") from None
    return value


def parse_ports(value):
    try:
        value = re.sub(r"\s*-\s*", "-", value.strip())
        return sorted(ports_from_spec(re.sub(r"[\s,،;]+", ",", value).strip(",")))
    except (ValueError, OverflowError):
        raise ValueError("فهرست پورت نامعتبر است؛ ۱ تا ۶۵۵۳۵، حداکثر ۱۰۰۰ پورت.") from None


class ProfileStore:
    def migrate_profiles(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS vless_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            uri TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
            revision INTEGER NOT NULL DEFAULT 1)""")
        db.execute("""CREATE TABLE IF NOT EXISTS profile_ports (
            profile_id INTEGER NOT NULL REFERENCES vless_profiles(id) ON DELETE CASCADE,
            port INTEGER NOT NULL CHECK(port BETWEEN 1 AND 65535),
            enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(profile_id, port))""")
        for table, columns in (
            ("subscriptions", (("name", "TEXT NOT NULL DEFAULT ''"),)),
            ("run_targets", (("source_key", "TEXT NOT NULL DEFAULT ''"),
                             ("source_name", "TEXT NOT NULL DEFAULT ''"),
                             ("source_revision", "INTEGER NOT NULL DEFAULT 0"))),
        ):
            existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            for name, definition in columns:
                if name not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        if db.execute("SELECT 1 FROM settings WHERE key='PROFILES_MIGRATED'").fetchone():
            return
        uri = db.execute("SELECT value FROM settings WHERE key='VLESS_URL'").fetchone()[0]
        if uri:
            cursor = db.execute("INSERT INTO vless_profiles(name,uri) VALUES (?,?)",
                                ("VLESS قبلی", uri))
            db.execute("INSERT INTO profile_ports(profile_id,port,enabled) "
                       "SELECT ?,port,enabled FROM ports", (cursor.lastrowid,))
        mode = db.execute("SELECT value FROM settings WHERE key='MODE'").fetchone()[0]
        db.execute("INSERT OR IGNORE INTO settings VALUES ('SCHEDULE_SCOPE',?)",
                   (mode if mode in {"vless", "subscription"} else "vless",))
        db.execute("INSERT INTO settings VALUES ('PROFILES_MIGRATED','1')")

    def profiles(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT p.*,COUNT(t.port) AS total,COALESCE(SUM(t.enabled),0) AS active "
                "FROM vless_profiles p LEFT JOIN profile_ports t ON t.profile_id=p.id "
                "GROUP BY p.id ORDER BY p.id")]

    def profile(self, pid):
        row = next((p for p in self.profiles() if p["id"] == pid), None)
        if row is None:
            raise ValueError("کانفیگ پیدا نشد.")
        return row

    def profile_ports(self, pid):
        with self.connect() as db:
            return [(r[0], bool(r[1])) for r in db.execute(
                "SELECT port,enabled FROM profile_ports WHERE profile_id=? ORDER BY port", (pid,))]

    def create_profile(self, name, uri, ports):
        name, uri = clean_name(name), validate_vless(uri)
        ports = parse_ports(",".join(map(str, ports)))
        with self.connect() as db:
            cur = db.execute("INSERT INTO vless_profiles(name,uri) VALUES (?,?)", (name, uri))
            db.executemany("INSERT INTO profile_ports(profile_id,port) VALUES (?,?)",
                           [(cur.lastrowid, p) for p in ports])
            return cur.lastrowid

    def edit_profile(self, pid, field, value=None):
        with self.connect() as db:
            if field == "name":
                cur = db.execute("UPDATE vless_profiles SET name=? WHERE id=?", (clean_name(value), pid))
            elif field == "uri":
                cur = db.execute("UPDATE vless_profiles SET uri=?,revision=revision+1 WHERE id=?",
                                 (validate_vless(value), pid))
            elif field == "toggle":
                cur = db.execute("UPDATE vless_profiles SET enabled=1-enabled WHERE id=?", (pid,))
            elif field == "delete":
                cur = db.execute("DELETE FROM vless_profiles WHERE id=?", (pid,))
            else:
                raise ValueError("عملیات نامعتبر.")
            if not cur.rowcount:
                raise ValueError("کانفیگ پیدا نشد.")

    def edit_profile_ports(self, pid, action, ports, expected=None):
        ports = parse_ports(",".join(map(str, ports)))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM vless_profiles WHERE id=?", (pid,)).fetchone():
                raise ValueError("کانفیگ پیدا نشد.")
            previous = [(r[0], bool(r[1])) for r in db.execute(
                "SELECT port,enabled FROM profile_ports WHERE profile_id=? ORDER BY port", (pid,))]
            if expected is not None and previous != expected:
                raise ValueError("فهرست تغییر کرده است؛ دوباره تأیید بگیرید.")
            if action == "replace":
                db.execute("DELETE FROM profile_ports WHERE profile_id=?", (pid,))
            if action in {"add", "replace"}:
                if action == "add" and len({p for p, _ in previous}.union(ports)) > MAX_TARGETS:
                    raise ValueError("حداکثر ۱۰۰۰ پورت برای هر کانفیگ.")
                db.executemany("INSERT OR IGNORE INTO profile_ports(profile_id,port) VALUES (?,?)",
                               [(pid, p) for p in ports])
            elif action == "remove":
                db.executemany("DELETE FROM profile_ports WHERE profile_id=? AND port=?",
                               [(pid, p) for p in ports])
            elif action == "toggle":
                db.executemany("UPDATE profile_ports SET enabled=1-enabled WHERE profile_id=? AND port=?",
                               [(pid, p) for p in ports])
            else:
                raise ValueError("عملیات نامعتبر.")

    def latest_port_status(self, pid, revision):
        with self.connect() as db:
            rows = db.execute(
                "SELECT t.port,r.status FROM run_targets t JOIN results r "
                "ON r.run_id=t.run_id AND r.sequence=t.sequence "
                "WHERE t.source_key=? AND t.source_revision=? ORDER BY t.run_id DESC,t.sequence DESC",
                (f"v{pid}", revision))
            result = {}
            for port, status in rows:
                result.setdefault(port, status)
            return result

    def edit_subscription(self, sid, action, value=None):
        with self.connect() as db:
            if action == "name":
                cur = db.execute("UPDATE subscriptions SET name=? WHERE id=?", (clean_name(value), sid))
            elif action == "toggle":
                cur = db.execute("UPDATE subscriptions SET enabled=1-enabled WHERE id=?", (sid,))
            else:
                raise ValueError("عملیات نامعتبر.")
            if not cur.rowcount:
                raise ValueError("اشتراک پیدا نشد.")

    def source_snapshot(self):
        # SQLite read transaction fixes URI, port membership and enabled states
        # at the same instant, before a potentially slow subscription refresh.
        with self.connect() as db:
            db.execute("BEGIN")
            profiles = [dict(p) for p in db.execute("SELECT * FROM vless_profiles ORDER BY id")]
            by_id = {p["id"]: p for p in profiles}
            for p in profiles:
                p["ports"] = []
            for pid, port, enabled in db.execute(
                    "SELECT profile_id,port,enabled FROM profile_ports ORDER BY profile_id,port"):
                by_id[pid]["ports"].append((port, bool(enabled)))
            subs = [dict(s) for s in db.execute("SELECT * FROM subscriptions ORDER BY id")]
            return profiles, subs

    def schedule_scope(self):
        return self.get("SCHEDULE_SCOPE") or "vless"

    def set_schedule_scope(self, scope):
        scope_keys(self, scope)
        with self.connect() as db:
            db.execute("INSERT INTO settings VALUES ('SCHEDULE_SCOPE',?) "
                       "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (scope,))


def sub_name(sub):
    return sub.get("name") or f"{safe_source_label(sub['url'])[:48]} #{sub['id']}"


def active_sources(store):
    return {**{f"v{p['id']}": p["name"] for p in store.profiles() if p["enabled"]},
            **{f"s{s['id']}": sub_name(s) for s in store.list_subscriptions() if s["enabled"]}}


def scope_keys(store, scope, available=None):
    if available is None:
        available = active_sources(store)
    if scope in {"all", "vless", "subscription"}:
        prefix = {"all": "", "vless": "v", "subscription": "s"}[scope]
        return [key for key in available if key.startswith(prefix)]
    selected = list(dict.fromkeys(scope.split(",")))
    if not selected or any(key not in available for key in selected):
        raise ValueError("منبع انتخاب‌شده حذف یا غیرفعال شده است.")
    return selected


def select_targets(store, scope, port=None, refresh=True, warnings=None):
    profiles_list, subs_list = store.source_snapshot()
    profiles = {f"v{p['id']}": p for p in profiles_list if p["enabled"]}
    subs = {f"s{s['id']}": s for s in subs_list if s["enabled"]}
    keys = scope_keys(store, scope, {**profiles, **subs})
    if port is not None and (len(keys) != 1 or not keys[0].startswith("v")):
        raise ValueError("برای تست یک پورت، یک کانفیگ VLESS انتخاب کنید.")
    result = []
    for key in keys:
        if key.startswith("v"):
            p = profiles.get(key)
            if not p or not p["enabled"]:
                raise ValueError("کانفیگ حذف یا غیرفعال شده است.")
            validate_vless(p["uri"])
            ports = [n for n, enabled in p["ports"] if enabled and
                     (port is None or n == port)]
            if not ports:
                if port is None and scope in {"all", "vless"}:
                    if warnings is not None:
                        warnings.append(f"⚠️ {p['name']}: پورت فعال ندارد؛ رد شد.")
                    continue
                raise ValueError(f"پورت فعال و قابل‌تست برای {p['name']} پیدا نشد.")
            result.extend(ScopedTarget(p["name"], p["uri"], n, key, p["name"], p["revision"])
                          for n in ports)
        else:
            s = subs.get(key)
            if not s or not s["enabled"]:
                raise ValueError("اشتراک حذف یا غیرفعال شده است.")
            label = sub_name(s)
            try:
                if refresh:
                    nodes, skipped = parse_subscription(fetch_subscription(s["url"]))
                    if skipped and warnings is not None:
                        warnings.append(f"⚠️ {label}: {skipped} کانفیگ نامعتبر یا پشتیبانی‌نشده رد شد.")
                    if not nodes:
                        raise ValueError()
                    store.save_subscription_targets(s["id"], nodes)
                else:
                    nodes = store.cached_targets(s["id"])
                if not nodes:
                    raise ValueError()
            except Exception:
                raise ValueError(f"تازه‌سازی یا دریافت اشتراک {label} ناموفق بود؛ تست شروع نشد.") from None
            result.extend(ScopedTarget(t.name, t.uri, t.port, key, label) for t in nodes)
        if len(result) > MAX_TARGETS:
            raise ValueError("حداکثر ۱۰۰۰ خروجی در هر اجرا؛ منابع کمتری انتخاب کنید.")
    if not result:
        raise ValueError("هیچ خروجی فعال برای تست وجود ندارد.")
    return result
