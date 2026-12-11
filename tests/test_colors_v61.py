import unittest
from unittest.mock import patch
from guardian.telegram_ui import markup, plain_markup, appearance
from guardian.bot import main_keyboard

class ColorsV61(unittest.TestCase):
    def test_native_semantic_styles(self):
        cases=[
            ("🚀 تست سرعت","q:home","success"),
            ("✨ تست جمنای","g:home","success"),
            ("📊 گزارش سرعت","q:latest","primary"),
            ("📊 گزارش جمنای","reports","primary"),
            ("📅 زمان‌بندی","sched:home","primary"),
            ("⚙️ تنظیمات","settings:home","primary"),
            ("🖥 وضعیت سیستم","status","primary"),
            ("⚙️ تنظیمات سرعت","groups:q:home","success"),
            ("⚙️ تنظیمات جمنای","groups:g:home","success"),
            ("🔐 ورود به Google","login","success"),
            ("✨ زمان‌بندی جمنای","schedule","success"),
            ("🚀 زمان‌بندی سرعت","q:schedule","success"),
            ("⚡ Quick","groups:q:quick","success"),
            ("🎯 آستانه‌ها","groups:q:thresholds","primary"),
            ("✏️ مقدار","q:edit:timeout","primary"),
            ("⬜ Mullvad","retry:q:25:toggle1:0","primary"),
            ("☑️ Mullvad","retry:q:25:toggle1:0","success"),
            ("⬜ PIA","choose:all:v1:0:0","primary"),
            ("🟢 PIA","v:view:1","success"),
            ("🔴 PIA","v:view:2","danger"),
            ("✅ حذف","v:delete:2","danger"),
            ("🛑 توقف تست","run:stop","danger"),
            ("🔙 بازگشت","q:home","primary"),
            ("🏠 منوی اصلی","home","primary"),
            ("1/2","noop","primary"),
            ("📸 اسکرین‌شات خطاها","evidence:1:list:0","primary"),
        ]
        for label,action,style in cases:
            with self.subTest(action=action,label=label):
                self.assertEqual(appearance(label,action)[0],style)

    def test_standard_icons_default_on_both_keyboards(self):
        with patch.dict("os.environ",{},clear=True):
            for row in main_keyboard().keyboard:
                for button in row:
                    self.assertIn(button.style,{"primary","success","danger"})
                    self.assertIsNone(button.icon_custom_emoji_id)
            buttons=markup([("🚀 تست سرعت","q:home"),("✨ تست جمنای","g:home"),("📊 گزارش جمنای","reports")]).inline_keyboard[0]
            self.assertEqual([b.text for b in buttons],["🚀 تست سرعت","✨ تست جمنای","📊 گزارش جمنای"])
            self.assertTrue(all(b.icon_custom_emoji_id is None for b in buttons))

    def test_optional_custom_never_strips_standard_icon(self):
        with patch.dict("os.environ",{"GUARDIAN_CUSTOM_EMOJI":"1"},clear=True),patch("guardian.telegram_ui._custom_enabled",True):
            keyboard=markup([("✨ تست جمنای","g:home")])
            b=keyboard.inline_keyboard[0][0]
            self.assertTrue(b.icon_custom_emoji_id)
            self.assertEqual(b.text,"✨ تست جمنای")
            plain=plain_markup(keyboard).inline_keyboard[0][0]
            self.assertIsNone(plain.icon_custom_emoji_id)
            self.assertEqual(plain.text,b.text)
