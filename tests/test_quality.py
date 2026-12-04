"""Network quality measurements: no real traffic in CI."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock
from types import SimpleNamespace
from contextlib import nullcontext

from guardian.storage import Store
from guardian.quality import (distribution, curl_args, curl_request, quality_targets, planned_mb,
    measure, udp_probe, stun_reply, quality_line, degradation, DEFAULTS)
from guardian.quality_ui import sorted_quality
from guardian.bot import GuardianBot

URI = "vless://00000000-0000-0000-0000-000000000001@example.com:443?type=tcp&security=none#Test"


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "db"
        self.store = Store(self.path)
        self.pid = self.store.create_profile("Manual", URI, [2001, 2002])

    def tearDown(self):
        self.tmp.cleanup()

    def test_persistent_settings_and_reference_no_change_to_gemini(self):
        self.store.set_quality("standard_down_mb", "12")
        self.store.set_quality("standard_up_mb", "3")
        self.store.set_quality("quick_interval", "30")
        self.store.set_quality_reference(self.pid, 443)
        new = Store(self.path)
        s = new.quality_settings()
        self.assertEqual(s["standard_down_mb"], 12)
        self.assertEqual(s["quick_interval"], 30)
        self.assertEqual(new.quality_reference(self.pid), 443)
        targets = quality_targets(new, f"v{self.pid}", 2001)
        self.assertEqual([(t.port, ref) for t,ref in targets], [(443,True),(2001,False)])
        self.assertEqual(new.profile_ports(self.pid), [(2001,True),(2002,True)])
        self.assertEqual(planned_mb("standard", s, len(targets)), 30)
        self.assertEqual(planned_mb("quick", s, 1000), 0)
        with self.assertRaises(ValueError):
            new.set_quality("standard_down_mb", "201")
        new.set_quality("auto_reference", "0")
        self.assertEqual(len(quality_targets(new,f"v{self.pid}",2001)),1)

    def test_history_manifest_pending_and_identity(self):
        targets = quality_targets(self.store, "all")
        old = self.store.begin_run(1)
        self.store.add_result(old,1,"legacy",2001,"WEB_OK","ok",1,"")
        rid = self.store.begin_quality("quick","all",self.store.quality_settings(),targets)
        self.store.save_quality(rid,1,"OK",{"median_ms":45.0})
        rows = self.store.quality_rows(rid)
        self.assertEqual(rows[1]["status"],"NOT_TESTED")
        self.assertEqual(self.store.run_entries(old)[0]["status"],"WEB_OK")
        self.store.finish_quality(rid,"completed")
        nxt = self.store.begin_quality("quick","all",self.store.quality_settings(),targets)
        self.assertEqual(self.store.quality_previous(rows[0]["identity"],nxt,"quick"),[{"median_ms":45.0}])
        self.assertEqual(Store(self.path).quality_run(nxt)["state"],"interrupted")
        self.assertNotIn(URI,json.dumps(rows))
        self.assertEqual([r["sequence"] for r in sorted_quality(rows,"delay")],[1,2])

    def test_latency_and_stun_validation(self):
        self.assertEqual(distribution([10,20,30,100]), {"min_ms":10,"median_ms":25,"p95_ms":100,"jitter_ms":30})
        self.assertIsNone(distribution([])["median_ms"])
        tid = b"x"*12
        packet = b"\0\0\0\1"+b"\x7f\0\0\1"+b"\x00\x01"+b"\x01\x01\0\0\x21\x12\xa4\x42"+tid
        self.assertTrue(stun_reply(packet,tid))
        self.assertFalse(stun_reply(packet,b"z"*12))
        self.assertFalse(stun_reply(b"",tid))
        with patch("guardian.quality.socket.create_connection",side_effect=OSError):
            result = udp_probe(18998,10,1,lambda:False)
        self.assertIsNone(result["udp_loss_pct"])
        self.assertEqual(result["udp_state"],"UNAVAILABLE")

    def test_proxy_forced_no_bypass_no_curlrc(self):
        args = curl_args(18998,12,"https://www.google.com/generate_204")
        self.assertEqual(args[:2],["curl","-q"])
        self.assertEqual(args[args.index("--proxy")+1],"socks5h://127.0.0.1:18998")
        self.assertEqual(args[args.index("--noproxy")+1],"")
        self.assertNotIn("--insecure",args)
        with patch("guardian.quality.subprocess.run",return_value=SimpleNamespace(
                returncode=0,stdout=b'{"http_code":503}')) as run:
            self.assertEqual(curl_request(18998,12,"https://www.google.com/generate_204"),(None,b""))
            self.assertIn("--proxy",run.call_args.args[0])

    def test_quick_mode_uses_no_bulk_transfer(self):
        target = quality_targets(self.store,"all")[0][0]
        with patch("guardian.quality.xray_socks",return_value=nullcontext()) as socks, \
             patch("guardian.quality.delay",return_value=80), \
             patch("guardian.quality.curl_request",return_value=({},b"ip=1.1.1.1\nloc=DE\n")), \
             patch("guardian.quality.transfer") as transfer:
            status,metrics = measure(target,"quick",DEFAULTS, self.store.settings(),lambda:False)
        self.assertEqual(status,"OK")
        self.assertEqual(metrics["median_ms"],80)
        self.assertEqual(metrics["http_failure_pct"],0)
        self.assertEqual(metrics["exit_ip"],"1.1.1.1")
        self.assertFalse(socks.call_args.kwargs["udp"])
        transfer.assert_not_called()

    def test_standard_missing_udp_not_fake_zero(self):
        target = quality_targets(self.store,"all")[0][0]
        with patch("guardian.quality.xray_socks",return_value=nullcontext()) as socks, \
             patch("guardian.quality.delay",return_value=80), \
             patch("guardian.quality.curl_request",return_value=({},b"ip=1.1.1.1\nloc=DE\n")), \
             patch("guardian.quality.transfer",return_value=(200,[100,120])) as transfer, \
             patch("guardian.quality.udp_probe",return_value={"udp_loss_pct":None,"udp_state":"NO_RESPONSE"}):
            status,metrics = measure(target,"standard",DEFAULTS,self.store.settings(),lambda:False)
        self.assertEqual(status,"PARTIAL")
        self.assertTrue(socks.call_args.kwargs["udp"])
        self.assertEqual(metrics["down_added_ms"],30)
        self.assertIsNone(metrics["udp_loss_pct"])
        self.assertEqual(transfer.call_args_list[0].args[3],20_000_000)
        self.assertEqual(transfer.call_args_list[1].args[3],5_000_000)

    def test_repeated_degradation_only(self):
        self.assertTrue(degradation([{"median_ms":350},{"median_ms":80},{"median_ms":90}],{"median_ms":360},300))
        self.assertFalse(degradation([{"median_ms":90},{"median_ms":80},{"median_ms":90}],{"median_ms":360},300))

class QualityTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_mode_button_and_reference_callback(self):
        with tempfile.TemporaryDirectory() as folder:
            bot = GuardianBot.__new__(GuardianBot)
            bot.store = Store(Path(folder)/"db")
            pid = bot.store.create_profile("A",URI,[2001])
            bot.view = AsyncMock()
            await bot.quality_modes(None,f"v{pid}",2001)
            callbacks = [b.callback_data for row in bot.view.call_args.args[2].inline_keyboard for b in row]
            self.assertIn(f"q:run:deep:v{pid}:2001",callbacks)
            bot.manager = SimpleNamespace(start_quality=MagicMock(return_value=(True,"ok")))
            bot.quality_home = AsyncMock()
            update = SimpleNamespace(effective_chat=SimpleNamespace(send_message=AsyncMock()))
            await bot.quality_button(update,SimpleNamespace(user_data={}),f"q:run:quick:r{pid}")
            bot.manager.start_quality.assert_called_once_with("quick",f"v{pid}",None,True)


class QualityVisualReportTests(unittest.TestCase):
    def row(self, port, delay, jitter, **extra):
        return {"source_key":"v1","source_name":"Test","name":"Test","port":port,
                "reference":False,"status":"OK","median_ms":delay,"jitter_ms":jitter,**extra}

    def test_quality_colors_separate_from_execution_status(self):
        from guardian.quality import grade, delay_grade, jitter_grade
        self.assertEqual(grade(self.row(1,80,5),DEFAULTS),"🟢")
        self.assertEqual(grade(self.row(1,180,20),DEFAULTS),"🟡")
        self.assertEqual(grade(self.row(1,80,80),DEFAULTS),"🔴")
        self.assertEqual(delay_grade(self.row(1,80,80),DEFAULTS),0)
        self.assertEqual(jitter_grade(self.row(1,80,80),DEFAULTS),2)
        r=self.row(1,None,None)
        self.assertEqual(grade(r,DEFAULTS),"⚪")

    def test_quick_report_bars_and_reference_count(self):
        from guardian.quality import quality_report_chunks, quality_counts, quality_line
        rows=[self.row(2001,80,5),self.row(2002,800,80),self.row(443,30,2,reference=True)]
        text="\n".join(quality_report_chunks(rows,DEFAULTS,"quick",max_chars=200))
        self.assertIn("🟢 2001",text)
        self.assertIn("🔴 2002",text)
        self.assertIn("█░░░░░░░░░",text)
        self.assertIn("██████████",text)
        self.assertNotIn("UDP loss",text)
        self.assertNotIn("Mbps",quality_line(rows[0],DEFAULTS,"quick"))
        self.assertEqual(sum(quality_counts(rows,DEFAULTS).values()),2)
        self.assertTrue(all(len(c)<=200 for c in quality_report_chunks(rows,DEFAULTS,"quick",max_chars=200)))

    def test_standard_missing_metrics_visible(self):
        from guardian.quality import quality_compact
        text=quality_compact(self.row(2001,80,5),DEFAULTS,"standard",100)
        self.assertIn("UDP loss N/A",text)
        self.assertIn("↓ N/A",text)
