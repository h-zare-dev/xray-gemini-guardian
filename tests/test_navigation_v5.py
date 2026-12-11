import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from guardian.bot import GuardianBot, main_keyboard
from guardian.storage import Store
from guardian.telegram_ui import markup
from guardian.quality import quality_summary, DEFAULTS

URI="vless://11111111-1111-4111-8111-111111111111@example.com:443?security=none&type=tcp"

class NavigationV5(unittest.IsolatedAsyncioTestCase):
    async def test_management_no_tests_and_direct_reachable(self):
        with tempfile.TemporaryDirectory() as d:
            bot=GuardianBot.__new__(GuardianBot)
            bot.store=Store(Path(d)/"db")
            pid=bot.store.create_profile("PIA",URI,[2001])
            bot.store.set_quality_reference(pid,2020)
            bot.view=AsyncMock()
            await bot.profile_view(None,pid)
            actions=lambda:[b.callback_data for row in bot.view.call_args.args[2].inline_keyboard for b in row]
            self.assertFalse(any(a.startswith(("run:","q:mode:","q:port:","v:test:")) for a in actions()))
            self.assertIn(f"q:ref:{pid}",actions())
            await bot.test_source(None,"q",f"v{pid}")
            self.assertIn(f"q:mode:r{pid}",actions())
            await bot.test_ports(None,"q",pid,0)
            self.assertIn(f"q:mode:v{pid}:2001",actions())
            await bot.test_ports(None,"g",pid,0)
            self.assertIn(f"run:v{pid}:2001",actions())

    def test_native_colors_and_optional_emoji(self):
        with patch.dict("os.environ",{"GUARDIAN_CUSTOM_EMOJI":"1","GUARDIAN_GEMINI_EMOJI_ID":"123456789"},clear=True):
            buttons=markup([("🚀 تست سرعت","q:home"),("✨ تست Gemini","g:home"),("🛑 توقف","run:stop")]).inline_keyboard[0]
            self.assertEqual([b.style for b in buttons],["success","success","danger"])
            self.assertEqual(buttons[1].icon_custom_emoji_id,"123456789")
            self.assertEqual(buttons[1].text,"✨ تست Gemini")
        self.assertTrue(main_keyboard().is_persistent)

    def test_vertical_summary_counts_unknown(self):
        rows=[dict(status="FAILED",reference=False),dict(status="OK",reference=True,median_ms=10)]
        text=quality_summary(rows,DEFAULTS)
        self.assertEqual(text.count("⚪ نامشخص: 1"),3)
        self.assertNotIn(" | ",text)
