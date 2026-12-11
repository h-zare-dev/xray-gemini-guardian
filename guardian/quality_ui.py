"""Telegram network quality panel; shared private-admin authorization."""
from __future__ import annotations

import asyncio
import csv
import html
import io
import json
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K

from .quality import (MODES, DEFAULTS, BOUNDS, quality_line, fmt, grade,
                      quality_summary, quality_compact)
from .profiles import active_sources
from .visual_reports import quality_images
from .telegram_ui import markup as keyboard

LABELS = {
    "quick_samples": "Quick: تعداد نمونه HTTPS",
    "standard_samples": "Standard: تعداد نمونه HTTPS",
    "deep_samples": "Deep: تعداد نمونه HTTPS",
    "standard_down_mb": "Standard: سقف دانلود MB", "standard_up_mb": "Standard: سقف آپلود MB",
    "deep_down_mb": "Deep: سقف دانلود MB", "deep_up_mb": "Deep: سقف آپلود MB",
    "timeout": "مهلت HTTPS (ثانیه)", "transfer_timeout": "مهلت انتقال (ثانیه)",
    "udp_timeout_ms": "مهلت UDP (ms)", "standard_udp_samples": "Standard: نمونه UDP",
    "deep_udp_samples": "Deep: نمونه UDP", "pause": "مکث بین خروجی‌ها (ثانیه)",
    "max_run_mb": "سقف حجم برنامه‌ریزی‌شده اجرا MB",
    "delay_warn_ms": "آستانه Delay (ms)", "jitter_warn_ms": "آستانه Jitter (ms)",
    "loss_warn_pct": "آستانه UDP loss (%)", "down_warn_mbps": "حداقل دانلود Mbps",
    "up_warn_mbps": "حداقل آپلود Mbps", "loaded_warn_ms": "آستانه افزایش Loaded latency (ms)",
    "quick_interval": "Quick: فاصله اجرا (دقیقه)", "standard_interval": "Standard: فاصله اجرا (دقیقه)",
    "deep_interval": "Deep: فاصله اجرا (دقیقه)", "auto_reference": "تست خودکار DIRECT (۰/۱)",
}
SORTS = {"seq": ("sequence", False), "delay": ("median_ms", False), "jitter": ("jitter_ms", False),
         "loss": ("udp_loss_pct", False), "down": ("down_mbps", True), "up": ("up_mbps", True)}
CSV_FIELDS = ["sequence", "source_key", "source_name", "name", "port", "reference", "status",
              "min_ms", "median_ms", "p95_ms", "jitter_ms", "http_sent", "http_received", "http_failure_pct",
              "udp_sent", "udp_received", "udp_loss_pct", "udp_jitter_ms", "udp_state",
              "down_mbps", "up_mbps", "cf_idle_ms", "cf_idle_samples", "down_loaded_ms", "up_loaded_ms",
              "down_added_ms", "up_added_ms", "down_loaded_samples", "up_loaded_samples",
              "reference_delay_ms", "reference_delta_ms", "reference_jitter_ms", "reference_down_mbps",
              "reference_up_mbps", "reference_udp_loss_pct", "exit_ip", "country", "error"]



def escape(s):
    return html.escape(str(s))


def sorted_quality(rows, key):
    field, reverse = SORTS.get(key, SORTS["seq"])
    known = [r for r in rows if r.get(field) is not None]
    unknown = [r for r in rows if r.get(field) is None]
    return sorted(known, key=lambda r: r[field], reverse=reverse)+unknown


class QualityUI:
    async def quality_home(self, update):
        s = self.store.quality_settings()
        runs = self.store.quality_runs(1)
        await self.view(update, "🚀 <b>تست سرعت</b>\n\n"
                        "بدون Chrome؛ از مسیر VLESS انتخابی.\n"
                        f"آخرین گزارش: #{runs[0]['id'] if runs else '—'}\n"
                        f"سقف حجم هر اجرا: {s['max_run_mb']} MB\n"
                        "Quick بدون انتقال حجیم؛ Standard و Deep شامل سرعت و UDP.",
                        keyboard([("🚀 تست همه خروجی‌ها", "q:mode:all")],
                                 [("🚀 انتخاب VLESS", "test:q:vless:0"), ("🚀 انتخاب اشتراک", "test:q:subscription:0")],
                                 [("🚀 تست منابع انتخابی", "q:pick:all:0")],
                                 [("📅 زمان‌بندی تست سرعت", "q:schedule")],
                                 [("📊 گزارش سرعت", "q:latest"), ("📈 تاریخچه سرعت", "q:history")],
                                 [("⏹ توقف تست", "run:stop"), ("🏠 منوی اصلی", "home")]))

    async def quality_modes(self, update, scope, port=None):
        s = self.store.quality_settings()
        suffix = f":{port}" if port is not None else ""
        await self.view(update, "🚀 <b>نوع تست سرعت</b>\n\n"
                        f"Quick: {s['quick_samples']} نمونه HTTPS؛ بدون دانلود/آپلود حجیم\n"
                        f"Standard: {s['standard_down_mb']} + {s['standard_up_mb']} MB برای هر خروجی\n"
                        f"Deep: {s['deep_down_mb']} + {s['deep_up_mb']} MB برای هر خروجی\n"
                        "UDP بدون پاسخ معتبر = N/A، نه صفر درصد. سقف انتقال شامل payload است.",
                        keyboard(*[[(f"🚀 {m.title()} Test", f"q:run:{m}:{scope}{suffix}")] for m in MODES],
                                 [("🔙 بازگشت", "q:home")]))

    async def quality_pick(self, update, context, scope, page, scheduling=False):
        items = list(active_sources(self.store).items())
        if scope in {"vless", "subscription"}:
            items = [(k,n) for k,n in items if k.startswith("v" if scope == "vless" else "s")]
        tag = ("schedule" if scheduling else "run", scope)
        if context.user_data.get("qtag") != tag:
            context.user_data["qtag"] = tag
            context.user_data["qselected"] = []
            if scheduling:
                saved = self.store.quality_settings()["scope"]
                names=active_sources(self.store)
                context.user_data["qselected"] = ([k for k in names if saved=="all" or
                    (saved=="vless" and k.startswith("v")) or (saved=="subscription" and k.startswith("s"))]
                    if saved in {"all","vless","subscription"} else [k for k in saved.split(",") if k in names])
        selected = context.user_data["qselected"]
        prefix = f"q:{'spick' if scheduling else 'pick'}:{scope}"
        visible, nav = self.page_rows(items, page, prefix)
        buttons = []
        for key, name in visible:
            row = [(f"{'☑️' if key in selected else '⬜'} {name[:32]}",
                    f"q:choose:{scope}:{key}:{page}:{int(scheduling)}")]
            if not scheduling:
                row.append(("🚀 تست", f"q:mode:{key}"))
            buttons.append(row)
        if scheduling:
            buttons += [[("📅 همه VLESS", "q:scope:vless"), ("📅 همه Subscription", "q:scope:subscription")],
                        [("📅 هر دو بخش", "q:scope:all")], [("✅ ذخیره انتخاب‌ها", "q:scope:selected")]]
        else:
            buttons += [[("🚀 تست همه این بخش", f"q:mode:{scope}")],
                        [("🚀 تست انتخاب‌شده‌ها", "q:mode:selected")]]
        buttons += [nav, [("🔙 بازگشت", "q:schedule" if scheduling else "q:home")]]
        await self.view(update, f"<b>انتخاب منابع تست سرعت</b>\nانتخاب‌شده: {len(selected)}"+
                        ("\n\nانتخاب فعلی:\n"+("\n".join("• "+escape(active_sources(self.store).get(k,k)[:48]) for k in selected[:20]) or "هیچ منبعی") if scheduling else ""),
                        keyboard(*buttons))

    async def quality_settings_panel(self, update, page):
        s = self.store.quality_settings()
        items = list(DEFAULTS)
        visible, nav = self.page_rows(items, page, "q:settings", 7)
        lines = "\n".join(f"{escape(LABELS[k])}: <code>{s[k]}</code>" for k in visible)
        buttons = [[(f"✏️ {LABELS[k]}", f"q:edit:{k}")] for k in visible]
        await self.view(update, "⚙️ <b>تنظیمات پایدار تست سرعت</b>\n\n"+lines+
                        "\n\nMB = ۱٬۰۰۰٬۰۰۰ بایت. تنظیمات جدید از اجرای بعدی اعمال می‌شوند.",
                        keyboard(*buttons, nav, [("🔙 تنظیمات", "settings:home"), ("🏠 منوی اصلی","home")]))

    async def quality_schedule_panel(self, update):
        s = self.store.quality_settings()
        scope = {"all":"همه منابع", "vless":"همه VLESS", "subscription":"همه Subscription"}.get(s["scope"])
        if scope is None:
            names = active_sources(self.store)
            scope = "، ".join(names.get(k,k+" (غیرفعال/حذف)") for k in s["scope"].split(","))
        await self.view(update, "📅 <b>زمان‌بندی تست سرعت</b>\n\n"+
                        "\n".join(f"{m.title()}: {s[m+'_interval']} دقیقه" for m in MODES)+
                        "\n۰ یعنی خاموش؛ حداقل فاصله فعال ۳۰ دقیقه.\nمنابع: "+escape(scope[:500]),
                        keyboard(*[[(f"✏️ فاصله {m.title()}", f"q:edit:{m}_interval")] for m in MODES],
                                 [("📅 انتخاب منابع", "q:spick:all:0")], [("🔙 زمان‌بندی", "sched:home"), ("🏠 منوی اصلی","home")]))

    async def quality_report(self, update, rid, sort="seq", page=0, source="all"):
        run = self.store.quality_run(rid)
        if not run:
            raise ValueError("گزارش سرعت پیدا نشد.")
        settings = json.loads(run["settings"])
        rows = self.store.quality_rows(rid)
        if source != "all":
            rows = [r for r in rows if r["source_key"] == source]
        rows = sorted_quality(rows, sort)
        visible, nav = self.page_rows(rows, page, f"q:report:{rid}:{sort}:{source}", 4)
        text = f"🚀 <b>گزارش سرعت #{rid}</b>\n"
        text += f"نوع: {escape(run['mode'].upper())}\nوضعیت: {escape(run['state'])}\nشروع: {escape(run['started_at'])}\n"
        text += f"خروجی‌های انتخاب‌شده: {len(rows)}\n"
        text += escape(quality_summary(rows, settings)) + "\n\n"
        for r in visible:
            text += escape(quality_line(r, settings, run["mode"])) + "\n"
            if r.get("reference_delta_ms") is not None:
                text += "Δ DIRECT: "+fmt(r["reference_delta_ms"], "ms")+"\n"
            if "reference_down_mbps" in r and run["mode"] != "quick":
                text += ("DIRECT ↓ "+fmt(r.get("reference_down_mbps"),"Mbps")+"\nDIRECT ↑ "+
                         fmt(r.get("reference_up_mbps"),"Mbps")+"\nDIRECT Loss "+
                         fmt(r.get("reference_udp_loss_pct"),"%")+"\n")
            text += "\n"
        buttons = [[(f"{grade(r, settings)} 📈 {r['port']} | {r['source_name'][:18]}", f"q:trend:{rid}:{r['sequence']}")]
                   for r in visible]
        sort_buttons = [("Delay","delay"),("Jitter","jitter"),("Loss","loss"),("↓ Mbps","down"),("↑ Mbps","up")]
        if run["mode"] == "quick":
            sort_buttons = sort_buttons[:2]
        buttons.extend([[(label,f"q:report:{rid}:{key}:{source}:0") for label,key in sort_buttons[:3]]])
        if len(sort_buttons)>3:
            buttons.append([(label,f"q:report:{rid}:{key}:{source}:0") for label,key in sort_buttons[3:]])
        buttons.extend([
                        [("🖼 نمودار تصویری", f"q:chart:{rid}:{source}"), ("📊 میله‌ای", f"q:bars:{rid}:{source}:0")],
                        [("📋 ترتیب اجرا", f"q:report:{rid}:seq:{source}:0"), ("🔗 فیلتر منبع", f"q:filter:{rid}:0")],
                        nav, [("📄 CSV", f"q:csv:{rid}"), ("📈 تاریخچه", "q:history")],
                        [("🔙 بازگشت", "q:home")]])
        await self.view(update, text, keyboard(*buttons))

    async def quality_chart(self, update, rid, source):
        run = self.store.quality_run(rid)
        if not run:
            raise ValueError("گزارش پیدا نشد.")
        rows = self.store.quality_rows(rid)
        if source != "all":
            rows = [r for r in rows if r["source_key"] == source]
        if not rows:
            raise ValueError("نتیجه‌ای موجود نیست.")
        images = await asyncio.to_thread(lambda: list(quality_images(rows,rid,run["mode"],json.loads(run["settings"]))))
        for i,data in enumerate(images,1):
            image = io.BytesIO(data)
            image.name = f"quality-{rid}-{i}.png"
            await update.effective_chat.send_photo(photo=image,caption=f"📊 #{rid} | {i}/{len(images)}")

    async def quality_bars(self, update, rid, source, page):
        run = self.store.quality_run(rid)
        if not run:
            raise ValueError("گزارش سرعت پیدا نشد.")
        settings = json.loads(run["settings"])
        rows = self.store.quality_rows(rid)
        if source != "all":
            rows = [r for r in rows if r["source_key"] == source]
        rows = sorted_quality(rows, "delay")
        scale = max([r["median_ms"] for r in rows if r.get("median_ms") is not None]+[1])
        visible, nav = self.page_rows(rows, page, f"q:bars:{rid}:{source}", 8)
        text = f"📊 <b>نمودار Delay #{rid}</b>\nمقیاس مشترک: ۰ تا {scale:.0f} ms؛ کمتر بهتر است.\n"
        text += escape(quality_summary(rows, settings))+"\n\n"
        for r in visible:
            text += escape(r["source_name"]+"\n"+quality_compact(r, settings, run["mode"], scale))+"\n\n"
        await self.view(update, text, keyboard(nav,[("🔙 گزارش",f"q:report:{rid}:seq:{source}:0")]))

    async def quality_history(self, update):
        runs = self.store.quality_runs(20)
        rows = [[(f"#{r['id']} | {r['mode'].upper()} | {r['state']} | {r['total']} خروجی",
                  f"q:report:{r['id']}:seq:all:0")] for r in runs]
        await self.view(update, "📈 <b>تاریخچه ۲۰ اجرای اخیر کیفیت</b>\n"
                        + ("گزارشی موجود نیست." if not rows else "گزارش موردنظر را انتخاب کنید."),
                        keyboard(*rows,[("🔙 بازگشت","q:home")]))

    async def quality_filter(self, update, rid, page):
        names = {}
        for r in self.store.quality_rows(rid):
            names.setdefault(r["source_key"],r["source_name"])
        visible, nav = self.page_rows(list(names.items()), page, f"q:filter:{rid}")
        await self.view(update, "🔗 <b>فیلتر منبع</b>",
                        keyboard(*[[(name[:40],f"q:report:{rid}:seq:{key}:0")] for key,name in visible],
                                 nav,[("📋 همه منابع",f"q:report:{rid}:seq:all:0")]))

    async def quality_csv(self, update, rid):
        if not self.store.quality_run(rid):
            raise ValueError("گزارش پیدا نشد.")
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in self.store.quality_rows(rid):
            # Avoid spreadsheet formula injection from subscription names.
            writer.writerow({k: ("'"+v if isinstance(v,str) and v.lstrip().startswith(("=","+","-","@")) else v)
                             for k,v in row.items()})
        file = io.BytesIO(buffer.getvalue().encode("utf-8-sig"))
        file.name = f"quality-{rid}.csv"
        await update.effective_chat.send_document(document=file, filename=file.name)

    async def quality_trend(self, update, rid, seq):
        run = self.store.quality_run(rid)
        row = next((r for r in self.store.quality_rows(rid) if r["sequence"] == seq), None)
        if not run or not row:
            raise ValueError("نتیجه پیدا نشد.")
        previous = self.store.quality_previous(row["identity"], rid, run["mode"])
        values = [r.get("median_ms") for r in reversed(previous)] + [row.get("median_ms")]
        max_value = max([v for v in values if v is not None]+[1])
        lines = []
        for v in values:
            bars = "█"*max(1,round(v/max_value*12)) if v is not None else "—"
            lines.append(f"{bars} {fmt(v,'ms')}")
        await self.view(update, "📈 <b>تاریخچه تأخیر</b>\n"+escape(row["source_name"])+
                        f" | {row['port']} | {run['mode'].upper()}\nقدیمی ← جدید\n<pre>"+
                        escape("\n".join(lines))+"</pre>\nآخرین سطر نتیجه اجرای انتخابی است.",
                        keyboard([("🔙 گزارش",f"q:report:{rid}:seq:all:0")]))

    async def quality_button(self, update, context, action):
        parts = action.split(":")
        op = parts[1]
        if op == "home":
            context.user_data.pop("qtag",None)
            context.user_data.pop("qselected",None)
            return await self.quality_home(update)
        if op == "mode":
            return await self.quality_modes(update, parts[2], int(parts[3]) if len(parts)>3 else None)
        if op == "run":
            mode, scope = parts[2:4]
            port = int(parts[4]) if len(parts)>4 else None
            if scope == "selected":
                scope = ",".join(context.user_data.get("qselected",[]))
                if not scope:
                    raise ValueError("ابتدا منابع را انتخاب کنید.")
            reference_only = scope.startswith("r") and scope[1:].isdigit()
            if reference_only:
                scope = "v"+scope[1:]
            await update.effective_chat.send_message("🚀 در حال آماده‌سازی تست سرعت…")
            _, message = await asyncio.to_thread(self.manager.start_quality, mode, scope, port, reference_only)
            await update.effective_chat.send_message(message)
            return await self.quality_home(update)
        if op in {"pick","spick"}:
            return await self.quality_pick(update,context,parts[2],int(parts[3]),op=="spick")
        if op == "choose":
            scope,key,page,scheduled = parts[2:6]
            tag = ("schedule" if scheduled=="1" else "run",scope)
            if context.user_data.get("qtag") != tag or key not in active_sources(self.store):
                raise ValueError("انتخاب منقضی شده یا منبع غیرفعال است.")
            selected = context.user_data.setdefault("qselected",[])
            if key in selected:
                selected.remove(key)
            else:
                selected.append(key)
            return await self.quality_pick(update,context,scope,int(page),scheduled=="1")
        if op == "scope":
            scope = parts[2]
            if scope == "selected":
                scope = ",".join(context.user_data.get("qselected",[]))
                if not scope:
                    raise ValueError("ابتدا منابع را انتخاب کنید.")
            self.store.set_quality_scope(scope)
            context.user_data.pop("qtag",None)
            context.user_data.pop("qselected",None)
            return await self.quality_schedule_panel(update)
        if op == "settings":
            return await self.quality_settings_panel(update,int(parts[2]))
        if op == "edit":
            key = parts[2]
            if key not in DEFAULTS:
                raise ValueError("تنظیم نامعتبر.")
            lo,hi = BOUNDS[key]
            return await self.prompt(update,context,f"q.edit.{key}",
                                     f"{escape(LABELS[key])}\nبازه: {lo}–{hi}\nمقدار فعلی: {self.store.quality_settings()[key]}")
        if op == "schedule":
            return await self.quality_schedule_panel(update)
        if op == "ref":
            pid = int(parts[2])
            self.store.profile(pid)
            return await self.prompt(update,context,f"q.ref.{pid}",
                "📍 شماره پورت DIRECT روی همین VLESS را وارد کنید. صفر یعنی حذف مرجع. این پورت باید واقعاً روی نود DIRECT باشد.")
        if op == "port":
            pid = int(parts[2])
            self.store.profile(pid)
            return await self.prompt(update,context,f"q.port.{pid}","🚀 شماره پورت فعال را وارد کنید.")
        if op == "latest":
            runs = self.store.quality_runs(1)
            if not runs:
                return await self.quality_history(update)
            return await self.quality_report(update,runs[0]["id"])
        if op == "history":
            return await self.quality_history(update)
        if op == "report":
            return await self.quality_report(update,int(parts[2]),parts[3],int(parts[5]),parts[4])
        if op == "chart":
            return await self.quality_chart(update,int(parts[2]),parts[3])
        if op == "bars":
            return await self.quality_bars(update,int(parts[2]),parts[3],int(parts[4]))
        if op == "filter":
            return await self.quality_filter(update,int(parts[2]),int(parts[3]))
        if op == "csv":
            return await self.quality_csv(update,int(parts[2]))
        if op == "trend":
            return await self.quality_trend(update,int(parts[2]),int(parts[3]))
        raise ValueError("دستور نامعتبر.")

    async def quality_input(self, update, context, pending, value):
        try:
            _,op,key = pending.split(".")
            if op == "edit":
                self.store.set_quality(key,value)
                context.user_data.pop("pending",None)
                await update.effective_chat.send_message("✅ تنظیم ذخیره شد.")
                if key.endswith("_interval"):
                    return await self.quality_schedule_panel(update)
                return await self.quality_settings_panel(update,list(DEFAULTS).index(key)//7)
            if op == "ref":
                pid = int(key)
                self.store.set_quality_reference(pid,int(value))
                context.user_data.pop("pending",None)
                await update.effective_chat.send_message("✅ مرجع ذخیره شد.")
                return await self.profile_view(update,pid)
            if op == "port":
                pid,port = int(key),int(value)
                if (port,True) not in self.store.profile_ports(pid):
                    raise ValueError("پورت فعال پیدا نشد.")
                context.user_data.pop("pending",None)
                return await self.quality_modes(update,f"v{pid}",port)
            raise ValueError("فرم نامعتبر.")
        except (ValueError,OverflowError) as exc:
            await update.effective_chat.send_message(f"⚠️ {str(exc)[:160]}\nدوباره تلاش کنید یا /cancel.")
