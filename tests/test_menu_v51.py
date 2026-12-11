import unittest
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from guardian.bot import GuardianBot, main_keyboard, NAVIGATION
from guardian.telegram_ui import markup, plain_markup
from guardian.storage import Store
from telegram.error import BadRequest

URI="vless://11111111-1111-4111-8111-111111111111@example.com:443?security=none&type=tcp"

class MenuTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_and_settings(self):
        with tempfile.TemporaryDirectory() as d:
            bot=GuardianBot.__new__(GuardianBot)
            bot.store=Store(Path(d)/"db")
            bot.manager=None
            bot.view=AsyncMock()
            await bot.home(None)
            buttons=[b for row in bot.view.call_args.args[2].inline_keyboard for b in row]
            by_action={b.callback_data:b for b in buttons}
            self.assertNotIn("v:list:0",by_action)
            self.assertNotIn("s:list:0",by_action)
            self.assertEqual(by_action["q:home"].style,"success")
            self.assertEqual(by_action["g:home"].style,"success")
            self.assertEqual(by_action["q:latest"].style,"primary")
            self.assertEqual(by_action["reports"].style,"primary")
            self.assertEqual(by_action["settings:home"].style,"primary")
            self.assertEqual(by_action["run:stop"].style,"danger")
            await bot.settings_menu(None)
            actions=[b.callback_data for row in bot.view.call_args.args[2].inline_keyboard for b in row]
            self.assertIn("v:list:0",actions)
            self.assertIn("s:list:0",actions)
            await bot.schedule_menu(None)
            actions=[b.callback_data for row in bot.view.call_args.args[2].inline_keyboard for b in row]
            self.assertIn("schedule",actions)
            self.assertIn("q:schedule",actions)

    async def test_schedule_selection_independent(self):
        with tempfile.TemporaryDirectory() as d:
            bot=GuardianBot.__new__(GuardianBot)
            bot.store=Store(Path(d)/"db")
            a=bot.store.create_profile("A",URI,[2001])
            b=bot.store.create_profile("B",URI,[2002])
            bot.view=AsyncMock()
            bot.store.set_schedule_scope(f"v{a}")
            bot.store.set_quality_scope(f"v{b}")
            ctx=SimpleNamespace(user_data={})
            await bot.source_button(None,ctx,"spick:all:0")
            await bot.quality_pick(None,ctx,"all",0,True)
            self.assertEqual(ctx.user_data["selected"],[f"v{a}"])
            self.assertEqual(ctx.user_data["qselected"],[f"v{b}"])
            await bot.quality_button(None,ctx,"q:scope:all")
            self.assertEqual(bot.store.schedule_scope(),f"v{a}")
            self.assertEqual(bot.store.quality_settings()["scope"],"all")

    async def test_custom_emoji_fallback(self):
        bot=GuardianBot.__new__(GuardianBot)
        api=SimpleNamespace(send_message=AsyncMock(side_effect=[BadRequest("emoji"),None]))
        with patch("guardian.telegram_ui._custom_enabled",True), patch.dict("os.environ",{"GUARDIAN_CUSTOM_EMOJI":"1"},clear=True):
            await bot.send_navigation(api,123,"test")
            self.assertEqual(api.send_message.await_count,2)
            self.assertFalse(any(b.icon_custom_emoji_id for row in api.send_message.call_args.kwargs["reply_markup"].keyboard for b in row))

    def test_public_icons_and_fallback(self):
        with patch("guardian.telegram_ui._custom_enabled",True),patch.dict("os.environ",{"GUARDIAN_CUSTOM_EMOJI":"1"},clear=True):
            keyboard=markup([("✨ تست Gemini","g:home"),("🚀 تست سرعت","q:home")])
            self.assertEqual(keyboard.inline_keyboard[0][0].icon_custom_emoji_id,"5309976928285915263")
            self.assertEqual(keyboard.inline_keyboard[0][1].icon_custom_emoji_id,"5080559991744627388")
            self.assertFalse(any(b.icon_custom_emoji_id for row in plain_markup(keyboard).inline_keyboard for b in row))
