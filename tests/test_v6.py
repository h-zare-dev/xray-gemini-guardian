import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from guardian.bot import GuardianBot
from guardian.storage import Store
from guardian.profiles import select_targets
from guardian.lifecycle import cleanup_photos, keep_error_photo, direct_target, scheduled_scope
from guardian.retest import eligible, resolve
from guardian.quality import DEFAULTS, target_identity, quality_targets
from guardian.report_menu import report_buttons

URI="vless://11111111-1111-4111-8111-111111111111@example.com:443?security=none&type=tcp"

class V6Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.store=Store(self.root/"db")
        self.a=self.store.create_profile("Mullvad",URI,[2001,2002])
        self.b=self.store.create_profile("PIA",URI,[2001,2003])
        self.bot=GuardianBot.__new__(GuardianBot)
        self.bot.store=self.store
        self.bot.view=AsyncMock()
        self.bot.manager=SimpleNamespace(start=MagicMock(return_value=(True,"ok")),start_quality=MagicMock(return_value=(True,"ok")))
        self.update=SimpleNamespace(effective_chat=SimpleNamespace(send_message=AsyncMock(),send_document=AsyncMock()))
        self.context=SimpleNamespace(user_data={})

    def callbacks(self):
        return [b.callback_data for row in self.bot.view.call_args.args[2].inline_keyboard for b in row]

    def test_enable_disable_and_scheduled_scope(self):
        self.store.set_schedule_scope(f"v{self.a},v{self.b}")
        self.store.edit_profile(self.a,"toggle")
        self.assertEqual({t.source_key for t in select_targets(self.store,"all")},{f"v{self.b}"})
        warnings=[]
        self.assertEqual(scheduled_scope(self.store,self.store.schedule_scope(),warnings),f"v{self.b}")
        self.assertTrue(warnings)
        self.store.edit_profile(self.a,"toggle")
        self.assertEqual(len(select_targets(self.store,"all")),4)

    def test_direct_outside_port_list(self):
        self.store.set_quality_reference(self.a,2020)
        self.assertEqual(direct_target(self.store,self.a).port,2020)
        self.store.edit_profile(self.a,"toggle")
        with self.assertRaises(ValueError):
            direct_target(self.store,self.a)

    def test_only_yellow_red(self):
        for status,median,want in [("OK",100,False),("OK",200,True),("OK",500,True),("FAILED",None,False),("NOT_TESTED",None,False)]:
            row=dict(status=status,median_ms=median,jitter_ms=1,reference=False)
            self.assertEqual(eligible(row,"q",DEFAULTS),want)
        self.assertFalse(eligible(dict(status="OK",median_ms=500,reference=True),"q",DEFAULTS))

    def test_photo_cleanup_only_owned_old_png(self):
        root=self.root/"reports"
        folder=root/"run_000001"
        folder.mkdir(parents=True)
        old=folder/"0001_2001_try1.png"
        recent=folder/"0002_2002_try1.png"
        other=folder/"unrelated.png"
        for p in (old,recent,other):
            p.write_bytes(b"image")
        now=time.time()
        for p in (old,other):
            os.utime(p,(now-91*86400,now-91*86400))
        self.assertEqual(cleanup_photos(root,now),1)
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists() and other.exists())
        retry=folder/"0002_2002_try2.png"
        retry.write_bytes(b"image")
        result=SimpleNamespace(status="WEB_OK",screenshot=str(retry))
        self.assertEqual(keep_error_photo(folder,2,2002,result).screenshot,"")
        self.assertFalse(recent.exists() or retry.exists())
        self.assertTrue(self.store.path.exists())

    async def test_gemini_retest_exact_source_and_no_default(self):
        targets=select_targets(self.store,"all")
        rid=self.store.begin_run(len(targets),targets)
        for i,t in enumerate(targets,1):
            self.store.add_result(rid,i,t.name,t.port,"NO_EDITOR" if t.port==2001 else "WEB_OK","",1,"")
        await self.bot.retry_panel(self.update,self.context,"g",rid,"open")
        self.assertEqual(self.context.user_data["retry"]["selected"],[])
        self.assertEqual([x for x in self.callbacks() if ":toggle" in x],[f"retry:g:{rid}:toggle1:0",f"retry:g:{rid}:toggle3:0"])
        await self.bot.retry_panel(self.update,self.context,"g",rid,"toggle3")
        await self.bot.retry_panel(self.update,self.context,"g",rid,"run")
        selected=self.bot.manager.start.call_args.kwargs["targets"]
        self.assertEqual([(t.source_key,t.port) for t in selected],[(f"v{self.b}",2001)])
        self.assertEqual(len(self.store.run_entries(rid)),4)

    async def test_speed_retest_mode_and_reference(self):
        targets=select_targets(self.store,"all")
        rid=self.store.begin_quality("standard","all",DEFAULTS,[(t,False) for t in targets])
        for i,t in enumerate(targets,1):
            self.store.save_quality(rid,i,"OK",dict(median_ms=400 if i==2 else 100,jitter_ms=1))
        await self.bot.retry_panel(self.update,self.context,"q",rid,"open")
        self.assertEqual([x for x in self.callbacks() if ":toggle" in x],[f"retry:q:{rid}:toggle2:0"])
        await self.bot.retry_panel(self.update,self.context,"q",rid,"toggle2")
        await self.bot.retry_panel(self.update,self.context,"q",rid,"deep")
        await self.bot.retry_panel(self.update,self.context,"q",rid,"run")
        args=self.bot.manager.start_quality.call_args
        self.assertEqual(args.args,("deep","retest"))
        self.assertEqual([(t.source_key,t.port) for t in args.kwargs["targets"]],[(f"v{self.a}",2002)])
        self.store.set_quality_reference(self.a,2020)
        result=quality_targets(self.store,"retest",settings=DEFAULTS,selected=args.kwargs["targets"])
        self.assertEqual([(t.port,ref) for t,ref in result],[(2020,True),(2002,False)])

    async def test_report_and_grouped_settings(self):
        targets=select_targets(self.store,"all")
        rid=self.store.begin_run(len(targets),targets)
        self.store.add_result(rid,1,targets[0].name,targets[0].port,"NO_EDITOR","",1,"")
        await self.bot.reports(self.update,rid)
        self.assertIn(f"retry:g:{rid}:open:0",self.callbacks())
        self.assertIn(f"evidence:{rid}:list:0",self.callbacks())
        self.assertFalse(any("reports:list:" in x for x in self.callbacks()))
        await self.bot.grouped_settings(self.update,"q")
        self.assertIn("groups:q:direct",self.callbacks())
        await self.bot.grouped_settings(self.update,"g","photos")
        self.assertIn("groups:g:photo_toggle",self.callbacks())

    async def test_no_six_image_limit(self):
        folder=self.root/"run_000001"
        folder.mkdir()
        targets=select_targets(self.store,"all")
        targets=targets*3
        rid=self.store.begin_run(len(targets),targets)
        for i,t in enumerate(targets,1):
            p=folder/f"{i:04d}_{t.port}_try1.png"
            p.write_bytes(b"photo")
            self.store.add_result(rid,i,t.name,t.port,"NO_EDITOR","",1,str(p))
        with patch("guardian.lifecycle.REPORT_DIR",self.root):
            await self.bot.evidence_panel(self.update,rid,"list",0)
            self.assertEqual(len([x for x in self.callbacks() if ":photo:" in x]),10)
            await self.bot.evidence_panel(self.update,rid,"list",1)
            self.assertEqual(len([x for x in self.callbacks() if ":photo:" in x]),2)
            await self.bot.evidence_panel(self.update,rid,"all",0)
            self.update.effective_chat.send_document.assert_awaited_once()
