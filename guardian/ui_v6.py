"""Grouped configuration, report-bound retest and error evidence panels."""
from __future__ import annotations
import asyncio
import html
import io
import json
import zipfile
from .telegram_ui import markup
from .quality import grade, MODES
from .config import EDITABLE_SETTINGS
from .lifecycle import safe_photo, RETENTION_DAYS
from .retest import eligible, resolve

G_GROUPS={
    "answer":("💬 دریافت پاسخ",("ANSWER_WAIT","TIMEOUT","READY_WAIT","RESPONSE_STABLE")),
    "retry":("🔁 تلاش مجدد",("RETRIES","RETRY_DELAY","PAUSE")),
    "photos":("📸 اسکرین‌شات‌ها",("SCREENSHOT_SEND",)),
    "account":("🔐 حساب Google",("STOP_ON_ACCOUNT_ISSUE",)),
    "advanced":("🔧 تنظیمات پیشرفته",("SOCKS_PORT","XRAY_STARTUP_TIMEOUT")),
}
Q_GROUPS={
    "quick":("⚡ Quick",("quick_samples",)),
    "standard":("🚀 Standard",("standard_samples","standard_down_mb","standard_up_mb","standard_udp_samples")),
    "deep":("🔬 Deep",("deep_samples","deep_down_mb","deep_up_mb","deep_udp_samples")),
    "thresholds":("🎯 آستانه‌های ارزیابی",("delay_warn_ms","jitter_warn_ms","loss_warn_pct","down_warn_mbps","up_warn_mbps","loaded_warn_ms")),
    "advanced":("🔧 تنظیمات پیشرفته",("timeout","transfer_timeout","udp_timeout_ms","pause","max_run_mb")),
    "direct":("📍 تنظیمات DIRECT",("auto_reference",)),
}
def esc(value):
    return html.escape(str(value))

class V6UI:
    async def grouped_settings(self,update,kind,group=None):
        from .quality_ui import LABELS
        groups=Q_GROUPS if kind=="q" else G_GROUPS
        title="سرعت" if kind=="q" else "جمنای"
        if group not in groups:
            await self.view(update,f"⚙️ <b>تنظیمات {title}</b>",
                            markup(*[[(name,f"groups:{kind}:{k}")] for k,(name,_) in groups.items()],
                                   [("🔙 تنظیمات","settings:home"),("🏠 منوی اصلی","home")]))
            return
        name,keys=groups[group]
        s=self.store.quality_settings() if kind=="q" else None
        buttons=[]
        lines=[]
        for k in keys:
            label=LABELS[k] if kind=="q" else EDITABLE_SETTINGS[k][0]
            value=s[k] if kind=="q" else self.store.get(k)
            if k=="SCREENSHOT_SEND":
                value="خاموش" if value=="none" else "فقط خطا"
                lines += ["ذخیره: فقط ناموفق‌ها",f"نگهداری: {RETENTION_DAYS} روز","پاک‌سازی خودکار: فعال",f"ارسال خودکار: {value}"]
                buttons.append([("🔄 تغییر ارسال خودکار","groups:g:photo_toggle")])
                continue
            lines.append(f"{esc(label)}: <code>{esc(value)}</code>")
            buttons.append([(f"{label}: {value}",f"q:edit:{k}" if kind=="q" else f"settings:edit:{k}")])
        if kind=="q" and group=="direct":
            for p in self.store.profiles():
                buttons.append([(f"📍 {p['name']} · {self.store.quality_reference(p['id']) or 'ثبت نشده'}",f"q:ref:{p['id']}")])
        if kind=="g" and group=="account":
            buttons.append([("🔐 مدیریت ورود","login")])
        if kind=="g" and group=="advanced":
            lines.append("این دو تنظیم داخلی بین موتورهای تست مشترک‌اند.")
        await self.view(update,f"<b>{esc(name)}</b>\n\n"+"\n".join(lines),
                        markup(*buttons,[("🔙 بازگشت",f"groups:{kind}:home"),("🏠 منوی اصلی","home")]))

    async def retry_panel(self,update,context,kind,rid,op,page=0):
        run=self.store.quality_run(rid) if kind=="q" else self.store.run(rid)
        if not run:
            raise ValueError("گزارش موجود نیست.")
        settings=json.loads(run["settings"]) if kind=="q" else None
        rows=self.store.quality_rows(rid) if kind=="q" else self.store.run_entries(rid)
        rows=[row for row in rows if eligible(row,kind,settings)]
        available={row["sequence"]:(row,target) for row in rows if (target:=resolve(self.store,row,kind)) is not None}
        state=context.user_data.get("retry")
        if op=="open":
            state={"kind":kind,"rid":rid,"selected":[],"mode":run["mode"] if kind=="q" else ""}
            context.user_data["retry"]=state
        if not state or (state["kind"],state["rid"])!=(kind,rid):
            raise ValueError("انتخاب منقضی شده؛ از گزارش دوباره باز کنید.")
        if op.startswith("toggle"):
            seq=int(op[6:])
            if seq not in available:
                raise ValueError("این پورت دیگر قابل تست نیست.")
            if seq in state["selected"]:
                state["selected"].remove(seq)
            else:
                state["selected"].append(seq)
        if op in MODES and kind=="q":
            state["mode"]=op
        selected=[seq for seq in state["selected"] if seq in available]
        if op=="run":
            if not selected or len(selected)!=len(state["selected"]):
                raise ValueError("پورت‌های فعال را دوباره انتخاب کنید.")
            targets=[available[seq][1] for seq in selected]
            if kind=="q":
                started,message=await asyncio.to_thread(self.manager.start_quality,state["mode"],"retest",targets=targets)
            else:
                started,message=await asyncio.to_thread(self.manager.start,targets=targets)
            await update.effective_chat.send_message(message)
            if started:
                context.user_data.pop("retry",None)
            return
        visible,nav=self.page_rows(list(available.items()),page,f"retry:{kind}:{rid}:page",10)
        buttons=[]
        for seq,(row,target) in visible:
            result=grade(row,settings) if kind=="q" else row["status"]
            tick="☑️" if seq in selected else "⬜"
            buttons.append([(f"{tick} {target.source_name[:20]} · {target.port} · {result}",f"retry:{kind}:{rid}:toggle{seq}:{page}")])
        if len(available)>10:
            buttons.append(nav)
        if kind=="q":
            buttons.append([(("☑️ " if state["mode"]==mode else "⬜ ")+mode.title(),f"retry:q:{rid}:{mode}:{page}") for mode in MODES])
        if selected:
            buttons.append([(("🚀" if kind=="q" else "✨")+f" اجرای تست ({len(selected)})",f"retry:{kind}:{rid}:run:{page}")])
        back=f"q:report:{rid}:seq:all:0" if kind=="q" else f"reports:view:{rid}"
        buttons.append([("🔙 بازگشت به گزارش",back)])
        await self.view(update,f"<b>تست مجدد {'سرعت' if kind=='q' else 'جمنای'}</b>\n"
                        f"قابل انتخاب: {len(available)}\nانتخاب‌شده: {len(selected)}\n"
                        f"غیرقابل تست (حذف/تغییر/غیرفعال): {len(rows)-len(available)}\n"
                        "پورت‌های موردنظر را انتخاب کنید.",markup(*buttons))

    async def evidence_panel(self,update,rid,op,page):
        rows=[r for r in self.store.run_entries(rid) if eligible(r,"g")]
        images=[(r,p) for r in rows if (p:=safe_photo(r.get("screenshot"))) is not None]
        if op=="all":
            if not images:
                return await update.effective_chat.send_message("تصویری موجود نیست.")
            def archives():
                batch=[];size=0
                for row,p in images:
                    try:
                        data=p.read_bytes()
                    except OSError:
                        continue
                    if batch and size+len(data)>35*1024**2:
                        yield batch
                        batch=[];size=0
                    batch.append((row,data));size+=len(data)
                if batch:
                    yield batch
            count=0
            for batch in archives():
                buffer=io.BytesIO()
                with zipfile.ZipFile(buffer,"w",compression=zipfile.ZIP_DEFLATED) as z:
                    for row,data in batch:
                        z.writestr(f"{row['sequence']:04d}_{row['port']}.png",data)
                count+=1
                buffer.seek(0)
                buffer.name=f"guardian-errors-{rid}-{count}.zip"
                await update.effective_chat.send_document(document=buffer,filename=buffer.name)
            if not count:
                await update.effective_chat.send_message("تصاویر دیگر روی دیسک موجود نیستند.")
            return
        if op=="photo":
            row=next((r for r,p in images if r["sequence"]==page),None)
            if row:
                return await self.send_latest_photo(update,rid,page)
            return await update.effective_chat.send_message("تصویر ثبت نشده یا منقضی شده است.")
        visible,nav=self.page_rows(rows,page,f"evidence:{rid}:list",10)
        buttons=[]
        for row in visible:
            if safe_photo(row.get("screenshot")):
                buttons.append([(f"📸 {row.get('source_name','')[:18]} · {row['port']} · {row['status']}",f"evidence:{rid}:photo:{row['sequence']}")])
        if len(rows)>10:
            buttons.append(nav)
        if images:
            buttons.append([("📥 دریافت همه تصاویر خطاها",f"evidence:{rid}:all:0")])
        missing=[f"{esc(r.get('source_name',''))} · {r['port']}" for r in visible if not safe_photo(r.get("screenshot"))]
        await self.view(update,f"📸 <b>اسکرین‌شات خطاها #{rid}</b>\n"
                        f"خطاها: {len(rows)}\nتصاویر موجود: {len(images)}\n"
                        f"ثبت نشده یا منقضی: {len(rows)-len(images)}\nنگهداری: {RETENTION_DAYS} روز"+
                        ("\n\nبدون تصویر در این بخش:\n"+"\n".join(missing) if missing else ""),
                        markup(*buttons,[("🔙 بازگشت به گزارش",f"reports:view:{rid}")]))
