import unittest
from io import BytesIO
from unittest.mock import AsyncMock
from types import SimpleNamespace
from PIL import Image
from guardian.visual_reports import quality_images, gemini_images, pages
from guardian.quality import DEFAULTS
from guardian.bot import GuardianBot, main_keyboard, NAVIGATION, NAV_ALIASES


class ChartsTest(unittest.TestCase):
    def row(self,i,**kw):
        return dict(source_key="v1",source_name="Mullvad",port=2000+i,status="OK",
                    country="SE",median_ms=120,jitter_ms=12,udp_loss_pct=0,
                    down_mbps=100,up_mbps=30,**kw)

    def test_quality_charts_pages_and_missing(self):
        rows=[self.row(i) for i in range(25)]
        rows[0]["median_ms"]=None
        rows[0]["reference"]=True
        self.assertEqual([len(a) for a,b in pages(rows)],[12,12,1])
        for mode,width in [("quick",660),("standard",1140),("deep",1140)]:
            images=list(quality_images(rows,4,mode,DEFAULTS))
            self.assertEqual(len(images),3)
            for data in images:
                with Image.open(BytesIO(data)) as img:
                    self.assertEqual(img.format,"PNG")
                    self.assertEqual(img.width,width)
                    img.verify()

    def test_gemini_and_sources(self):
        rows=[self.row(1),self.row(2)]
        rows[0]["status"]="WEB_OK"
        rows[1].update(source_key="v2",status="NOT_TESTED")
        self.assertEqual(len(list(gemini_images(rows,3))),2)

    def test_persistent_menu(self):
        keyboard=main_keyboard()
        self.assertTrue(keyboard.is_persistent)
        self.assertEqual({NAVIGATION.get(button.text) or NAV_ALIASES[button.text] for row in keyboard.keyboard for button in row},set(NAVIGATION.values()))


class NavigationTest(unittest.IsolatedAsyncioTestCase):
    async def test_navigation_cancels_pending_and_opens_fresh_panel(self):
        bot=GuardianBot.__new__(GuardianBot)
        bot.allowed=AsyncMock(return_value=True)
        bot.profile_list=AsyncMock()
        update=SimpleNamespace(message=SimpleNamespace(text="🔗 مدیریت VLESS"))
        context=SimpleNamespace(user_data={"pending":"v.newuri","new_profile":{"name":"x"}})
        await bot.input(update,context)
        bot.profile_list.assert_awaited_once_with(update)
        self.assertEqual(context.user_data,{})
