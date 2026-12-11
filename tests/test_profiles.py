"""Migration, per-profile isolation, selection, reports and Telegram workflows."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace

from guardian.storage import Store
from guardian.profiles import parse_ports, select_targets, ScopedTarget
from guardian.reporting import full_report_chunks
from guardian.bot import GuardianBot

URI = "vless://00000000-0000-0000-0000-000000000001@example.com:443?type=tcp&security=none#Test"
URI2 = URI.replace("example.com", "example.net")


class ProfilesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "guardian.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_real_legacy_schema_upgrade(self):
        import sqlite3
        old_path = Path(self.temp.name) / "legacy.sqlite3"
        with sqlite3.connect(old_path) as db:
            db.executescript("""
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE ports(port INTEGER PRIMARY KEY,enabled INTEGER NOT NULL);
                CREATE TABLE subscriptions(id INTEGER PRIMARY KEY AUTOINCREMENT,url TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 1,updated_at TEXT);
                CREATE TABLE run_targets(run_id INTEGER NOT NULL,sequence INTEGER NOT NULL,
                    name TEXT NOT NULL,port INTEGER NOT NULL,PRIMARY KEY(run_id,sequence));
            """)
            db.executemany("INSERT INTO settings VALUES (?,?)", [("VLESS_URL", URI), ("MODE", "vless")])
            db.execute("INSERT INTO ports VALUES (2001,1)")
            db.execute("INSERT INTO subscriptions(url) VALUES ('https://example.com/sub')")
        migrated = Store(old_path)
        self.assertEqual(len(migrated.profiles()), 1)
        self.assertEqual(migrated.profile_ports(migrated.profiles()[0]["id"]), [(2001, True)])
        self.assertEqual(migrated.list_subscriptions()[0]["name"], "")
        targets = select_targets(migrated, "vless")
        rid = migrated.begin_run(1, targets)
        self.assertEqual(migrated.run_entries(rid)[0]["source_key"], "v1")

    def test_existing_database_migration_is_idempotent(self):
        self.store.set("VLESS_URL", URI)
        self.store.set("MODE", "subscription")
        self.store.add_ports([2001, 2002])
        self.store.toggle_port(2002)
        old = self.store.begin_run(1)
        self.store.add_result(old, 1, "old", 2001, "WEB_OK", "ok", 1, "")
        with self.store.connect() as db:
            db.execute("DELETE FROM settings WHERE key IN ('PROFILES_MIGRATED','SCHEDULE_SCOPE')")
        migrated = Store(self.path)
        p = migrated.profiles()[0]
        self.assertEqual(p["uri"], URI)
        self.assertEqual(migrated.profile_ports(p["id"]), [(2001, True), (2002, False)])
        self.assertEqual(migrated.schedule_scope(), "subscription")
        self.assertEqual(migrated.run_entries(old)[0]["status"], "WEB_OK")
        self.assertEqual(len(Store(self.path).profiles()), 1)
        migrated.edit_profile(p["id"], "delete")
        self.assertEqual(Store(self.path).profiles(), [])

    def test_independent_ports_and_atomic_replace(self):
        a = self.store.create_profile("Mullvad", URI, [2001, 2002])
        b = self.store.create_profile("Surfshark", URI2, [2001, 2003])
        self.assertEqual(parse_ports("2001-2003\n2003،2005"), [2001, 2002, 2003, 2005])
        with self.assertRaises(ValueError):
            self.store.edit_profile_ports(a, "replace", [70000])
        self.assertEqual(self.store.profile_ports(a), [(2001, True), (2002, True)])
        self.store.edit_profile_ports(a, "replace", [21001, 21002])
        self.assertEqual(self.store.profile_ports(b), [(2001, True), (2003, True)])
        self.assertEqual(self.store.profile_ports(a), [(21001, True), (21002, True)])
        with self.assertRaises(ValueError):
            self.store.edit_profile_ports(a, "replace", [3000], [(2001, True)])
        self.store.edit_profile_ports(b, "toggle", [2003])
        self.assertEqual([(t.port, t.uri) for t in select_targets(self.store, f"v{b}", 2001)],
                         [(2001, URI2)])
        with self.assertRaises(ValueError):
            select_targets(self.store, f"v{b}", 2003)

    def test_snapshot_and_report_identity(self):
        a = self.store.create_profile("Mullvad", URI, [2001])
        b = self.store.create_profile("Surfshark", URI2, [2001])
        targets = select_targets(self.store, "vless")
        self.assertEqual([t.source_key for t in targets], [f"v{a}", f"v{b}"])
        self.assertEqual([t.uri for t in targets], [URI, URI2])
        rid = self.store.begin_run(2, targets)
        self.store.edit_profile(a, "name", "Renamed")
        self.store.edit_profile(b, "uri", URI)
        self.store.add_result(rid, 1, "Mullvad", 2001, "WEB_OK", "ok", 1, "")
        self.store.add_result(rid, 2, "Surfshark", 2001, "REGION_BLOCKED", "blocked", 1, "")
        entries = self.store.run_entries(rid)
        self.assertEqual([r["source_name"] for r in entries], ["Mullvad", "Surfshark"])
        self.assertEqual(self.store.latest_port_status(a, 1), {2001: "WEB_OK"})
        self.assertEqual(self.store.latest_port_status(b, 2), {})
        report = "\n".join(full_report_chunks(entries))
        self.assertIn("Mullvad", report)
        self.assertIn("Surfshark", report)
        self.store.edit_profile(a, "delete")
        self.assertEqual(len(self.store.run_entries(rid)), 2)

    @patch("guardian.profiles.fetch_subscription", return_value=URI2)
    def test_all_subscription_and_vless_use_actual_port(self, fetch):
        a = self.store.create_profile("Manual", URI, [2001, 2002])
        self.store.add_subscription("https://example.net/sub")
        sid = self.store.list_subscriptions()[0]["id"]
        self.store.edit_subscription(sid, "name", "My subscription")
        targets = select_targets(self.store, "all")
        self.assertEqual([t.port for t in targets], [2001, 2002, 443])
        self.assertEqual([t.source_key for t in targets], [f"v{a}", f"v{a}", f"s{sid}"])
        fetch.assert_called_once()
        fetch.side_effect = ValueError("unavailable")
        with self.assertRaises(ValueError):
            select_targets(self.store, "all")
        self.assertEqual(len(self.store.cached_targets(sid)), 1)
        self.store.edit_subscription(sid, "toggle")
        self.assertEqual(self.store.cached_targets(sid), [])
        self.assertEqual(len(self.store.cached_targets(sid, include_disabled=True)), 1)
        self.assertEqual(len(select_targets(self.store, "all")), 2)

    def test_limit_no_silent_truncation_and_schedule(self):
        a = self.store.create_profile("A", URI, list(range(1, 1001)))
        b = self.store.create_profile("B", URI, [2001])
        with self.assertRaises(ValueError):
            select_targets(self.store, "vless")
        self.store.set_schedule_scope(f"v{a}")
        self.assertEqual(Store(self.path).schedule_scope(), f"v{a}")
        self.assertEqual(len(select_targets(self.store, self.store.schedule_scope())), 1000)
        self.store.edit_profile(a, "toggle")
        with self.assertRaises(ValueError):
            select_targets(self.store, self.store.schedule_scope())


class TelegramProfilesTests(unittest.IsolatedAsyncioTestCase):
    async def test_profile_menu_and_single_port_callback(self):
        with tempfile.TemporaryDirectory() as folder:
            bot = GuardianBot.__new__(GuardianBot)
            bot.store = Store(Path(folder) / "db")
            pid = bot.store.create_profile("Mullvad", URI, [2001, 2002])
            bot.view = AsyncMock()
            await bot.profile_port_list(None, pid, 0)
            keyboard = bot.view.call_args.args[2].inline_keyboard
            callbacks = [b.callback_data for row in keyboard for b in row]
            self.assertFalse(any(c.startswith(("run:","q:mode:")) for c in callbacks))
            await bot.test_ports(None, "g", pid, 0)
            callbacks = [b.callback_data for row in bot.view.call_args.args[2].inline_keyboard for b in row]
            self.assertIn(f"run:v{pid}:2001", callbacks)
            self.assertIn(f"run:v{pid}:2002", callbacks)
            bot.start_scope = AsyncMock()
            await bot.source_button(None, SimpleNamespace(user_data={}), f"run:v{pid}:2001")
            bot.start_scope.assert_awaited_once_with(None, f"v{pid}", 2001)

    async def test_replace_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as folder:
            bot = GuardianBot.__new__(GuardianBot)
            bot.store = Store(Path(folder) / "db")
            pid = bot.store.create_profile("A", URI, [2001])
            bot.allowed = AsyncMock(return_value=True)
            bot.view = AsyncMock()
            bot.profile_view = AsyncMock()
            update = SimpleNamespace(message=SimpleNamespace(text="21001-21002"),
                                     effective_chat=SimpleNamespace(send_message=AsyncMock()))
            ctx = SimpleNamespace(user_data={"pending": f"v.replace.{pid}"})
            await bot.input(update, ctx)
            self.assertEqual(bot.store.profile_ports(pid), [(2001, True)])
            action = bot.view.call_args.args[2].inline_keyboard[0][0].callback_data
            await bot.source_button(update, ctx, action)
            self.assertEqual(bot.store.profile_ports(pid), [(21001, True), (21002, True)])


if __name__ == "__main__":
    unittest.main()
