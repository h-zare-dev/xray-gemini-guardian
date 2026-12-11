"""Persian inline-button Telegram control panel; private admins only."""
from __future__ import annotations

import asyncio
import csv
import html
import io
import logging
from urllib.parse import urlparse

from telegram import InlineKeyboardButton as B
from telegram import InlineKeyboardMarkup as K
from telegram import Update, BotCommand, ReplyKeyboardMarkup
from telegram.constants import ChatType
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes
from telegram.ext import MessageHandler, filters

from .config import EDITABLE_SETTINGS, REPORT_DIR, bootstrap_credentials, validate_setting
from .manager import RunManager, STATUS_ICON
from .reporting import filtered, summary
from .sources import fetch_subscription, parse_subscription, validate_subscription_url
from .profiles import (active_sources, clean_name, parse_ports, sub_name, validate_vless)
from .storage import Store
from .quality_ui import QualityUI
from .ui_v6 import V6UI, G_GROUPS
from .report_menu import report_buttons
from .lifecycle import snapshot, cleanup_photos, direct_target, safe_photo
from .retest import eligible
from . import __version__
import subprocess
import time
from .telegram_ui import markup, reply_button, strip_icon, has_custom, plain_markup, disable_custom

log = logging.getLogger(__name__)
SETTINGS_KEYS = list(EDITABLE_SETTINGS)
NAVIGATION = {
    "🏠 منوی اصلی": "home",
    "🚀 تست سرعت": "quality_home",
    "✨ تست جمنای": "gemini_home",
    "📊 گزارش سرعت": "latest_quality",
    "📊 گزارش جمنای": "reports",
    "📅 زمان‌بندی": "schedule_menu",
    "⚙️ تنظیمات": "settings_menu",
    "🖥 وضعیت سیستم": "status",
    "🛑 توقف تست": "stop",
}
LEGACY_NAVIGATION = {"🧪 تست کیفیت": "quality_home", "📊 گزارش کیفیت": "latest_quality",
                     "⏹ توقف تست": "stop", "🔗 مدیریت کانفیگ‌ها": "profile_list",
                     "📡 مدیریت اشتراک‌ها": "subscription_list"}
LEGACY_NAVIGATION.update({"🔗 مدیریت VLESS":"profile_list","📡 مدیریت Subscription":"subscription_list",
                          "✨ تست Gemini":"gemini_home","تست Gemini":"gemini_home","📋 گزارش Gemini":"reports","گزارش Gemini":"reports",
                          "📋 گزارش جمنای":"reports","📋 وضعیت سیستم":"status"})
NAV_ALIASES = {strip_icon(label): action for label,action in NAVIGATION.items()}


def main_keyboard():
    labels = list(NAVIGATION)
    rows = [labels[1:3], labels[3:5], labels[5:7], [labels[0], labels[7]], [labels[8]]]
    return ReplyKeyboardMarkup([[reply_button(x) for x in row] for row in rows],
                               resize_keyboard=True, is_persistent=True,
                               one_time_keyboard=False)


def clear_navigation(context):
    for key in ("pending", "new_profile", "port_confirmation", "selected",
                "selection_tag", "qtag", "qselected", "retry"):
        context.user_data.pop(key, None)



def short(text, maximum=60):
    return text if len(text) <= maximum else text[:maximum - 1] + "…"


class GuardianBot(V6UI, QualityUI):
    def __init__(self):
        token, admin_ids = bootstrap_credentials()
        self.admin_ids = frozenset(admin_ids)
        self.store = Store()
        self.manager: RunManager | None = None
        self.app = (Application.builder().token(token)
                    .post_init(self.post_init).build())
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("menu", self.start))
        self.app.add_handler(CommandHandler("cancel", self.cancel))
        self.app.add_handler(CommandHandler("quality", self.nav_command))
        self.app.add_handler(CommandHandler("speed", self.nav_command))
        self.app.add_handler(CommandHandler("schedule", self.nav_command))
        self.app.add_handler(CommandHandler("emojiid", self.emoji_id))
        self.app.add_handler(CommandHandler("vless", self.nav_command))
        self.app.add_handler(CommandHandler("reports", self.nav_command))
        self.app.add_handler(CommandHandler("gemini", self.nav_command))
        self.app.add_handler(CommandHandler("stop", self.nav_command))
        self.app.add_handler(CallbackQueryHandler(self.button))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.input))
        self.app.add_error_handler(self.error_handler)

    async def post_init(self, app: Application):
        self.manager = RunManager(self.store, app.bot, tuple(sorted(self.admin_ids)),
                                  asyncio.get_running_loop())
        if app.job_queue:
            app.job_queue.run_repeating(self.schedule_tick, interval=60, first=60)
        try:
            await app.bot.set_my_commands([
                BotCommand("menu", "منوی اصلی"), BotCommand("speed", "تست سرعت"),
                BotCommand("vless", "مدیریت کانفیگ‌ها"), BotCommand("reports", "گزارش سرعت"),
                BotCommand("gemini", "تست جمنای"), BotCommand("schedule", "زمان‌بندی"),
                BotCommand("stop", "توقف تست"),
                BotCommand("cancel", "لغو فرم")])
        except Exception:
            log.warning("Telegram command menu unavailable")
        # No full VLESS URI, subscription secret, password, or Google cookie is logged.
        for admin_id in self.admin_ids:
            try:
                await self.send_navigation(app.bot, admin_id,
                    "🛡 Gemini Guardian آماده است. از منوی ثابت پایین استفاده کنید.")
            except Exception:
                # Each admin must press Start first; one unavailable chat must
                # not prevent other administrators from using the bot.
                log.info("Startup message unavailable for admin %d; send /start first.", admin_id)

    async def send_navigation(self, bot, chat_id, text):
        kb=main_keyboard()
        try:
            await bot.send_message(chat_id=chat_id,text=text,reply_markup=kb)
        except BadRequest:
            if not has_custom(kb):
                raise
            # A real send tests permission; sticker lookup alone cannot.
            disable_custom()
            await bot.send_message(chat_id=chat_id,text=text,reply_markup=main_keyboard())
            log.warning("Custom emoji rejected; standard emoji enabled")

    async def schedule_tick(self, context: ContextTypes.DEFAULT_TYPE):
        if self.manager:
            if not self.manager.running and time.monotonic()-getattr(self,"_last_cleanup",-3600)>=3600:
                await asyncio.to_thread(cleanup_photos)
                self._last_cleanup=time.monotonic()
            await asyncio.to_thread(self.manager.maybe_schedule)
            await asyncio.to_thread(self.manager.maybe_schedule_quality)

    async def allowed(self, update: Update) -> bool:
        user = update.effective_user
        chat = update.effective_chat
        if user and user.id in self.admin_ids and chat and chat.type == ChatType.PRIVATE:
            return True
        if update.callback_query:
            await update.callback_query.answer("⛔ دسترسی مجاز نیست.", show_alert=True)
        elif update.message:
            await update.message.reply_text("⛔ این ربات خصوصی است.")
        return False

    async def view(self, update: Update, text: str, keyboard=None):
        # Reuse one message as a panel. Ask questions in a fresh message.
        if update.callback_query:
            try:
                await update.callback_query.edit_message_text(
                    text, reply_markup=keyboard, parse_mode="HTML",
                    disable_web_page_preview=True)
                return
            except Exception:
                pass
        try:
            await update.effective_chat.send_message(
                text, reply_markup=keyboard, parse_mode="HTML",
                disable_web_page_preview=True)
        except BadRequest:
            if not has_custom(keyboard):
                raise
            disable_custom()
            await update.effective_chat.send_message(text,reply_markup=plain_markup(keyboard),
                parse_mode="HTML",disable_web_page_preview=True)

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.allowed(update):
            return
        clear_navigation(context)
        await self.send_navigation(context.bot,update.effective_chat.id,"🛡 منوی ثابت مدیریت فعال است.")
        await self.home(update)

    async def nav_command(self, update, context):
        if not await self.allowed(update):
            return
        command = update.message.text.split()[0].split("@")[0].lstrip("/")
        action = {"quality": "quality_home", "speed": "quality_home", "vless": "profile_list",
                  "reports": "latest_quality", "gemini": "gemini_home", "schedule":"schedule_menu", "stop": "stop"}.get(command)
        if action:
            return await self.navigate(update, context, action)

    async def emoji_id(self, update, context):
        if not await self.allowed(update):
            return
        message = update.message.reply_to_message
        ids = [e.custom_emoji_id for e in ((message.entities or ()) + (message.caption_entities or ()))
               if e.type == "custom_emoji"] if message else []
        await update.message.reply_text("\n".join(ids) if ids else
            "به پیامی که Custom Emoji دارد Reply کنید و /emojiid را بفرستید.")

    async def navigate(self, update, context, action):
        clear_navigation(context)
        if action == "latest_quality":
            runs = self.store.quality_runs(1)
            if runs:
                return await self.quality_report(update, runs[0]["id"])
            return await self.quality_history(update)
        if action == "stop":
            await update.effective_chat.send_message(self.manager.stop())
            return await self.home(update)
        if action == "settings":
            return await self.settings_menu(update)
        return await getattr(self, action)(update)

    async def home(self, update: Update):
        profiles = self.store.profiles()
        subs = self.store.list_subscriptions()
        active = [p for p in profiles if p["enabled"]]
        running = self.manager.running if self.manager else False
        await self.view(update,
            "🛡 <b>GUARDIAN</b>\n\n"
            f"وضعیت: {'در حال اجرا ⏳' if running else 'آماده ✅'}\n"
            f"🔗 کانفیگ‌ها: {len(active)} فعال از {len(profiles)}\n"
            f"🔌 پورت فعال: {sum(p['active'] for p in active)}\n"
            f"📡 اشتراک فعال: {sum(s['enabled'] for s in subs)}\n\n"
            "بخش موردنظر را انتخاب کنید.",
            markup([("🚀 تست سرعت", "q:home"), ("✨ تست جمنای", "g:home")],
                   [("📊 گزارش سرعت", "q:latest"), ("📊 گزارش جمنای", "reports")],
                   [("📅 زمان‌بندی", "sched:home"), ("⚙️ تنظیمات", "settings:home")],
                   [("🖥 وضعیت سیستم", "status")],
                   [("🛑 توقف تست", "run:stop")]))

    async def gemini_home(self, update):
        await self.view(update, "✨ <b>تست جمنای</b>\n\n"
                        "بررسی پاسخ واقعی جمنای در وب.\nمنبع یا پورت موردنظر را انتخاب کنید.",
                        markup([("✨ تست همه", "run:all")],
                               [("✨ انتخاب کانفیگ", "test:g:vless:0"), ("✨ انتخاب اشتراک", "test:g:subscription:0")],
                               [("✨ انتخاب چند منبع", "pick:all:0")],
                               [("🏠 منوی اصلی", "home")]))


    async def settings_menu(self, update):
        await self.view(update, "⚙️ <b>تنظیمات</b>\n\nتنظیمات هر آزمون مستقل است.",
                        markup([("🔗 مدیریت کانفیگ‌ها", "v:list:0"), ("📡 مدیریت اشتراک‌ها", "s:list:0")],
                               [("⚙️ تنظیمات سرعت", "groups:q:home"), ("⚙️ تنظیمات جمنای", "groups:g:home")],
                               [("🔐 ورود به Google", "login")],
                               [("🏠 منوی اصلی", "home")]))

    async def schedule_menu(self, update):
        speed=self.store.quality_settings()
        interval=int(self.store.get("SCHEDULE_MINUTES"))
        def state(value):
            return f"هر {value} دقیقه" if value else "خاموش"
        await self.view(update,"📅 <b>زمان‌بندی خودکار</b>\n\n"
                        f"✨ جمنای: {state(interval)}\n\n"
                        "🚀 تست سرعت\n"+"\n".join(f"{m.title()}: {state(speed[m+'_interval'])}" for m in ("quick","standard","deep"))+
                        "\n\nمنابع و فاصله هر بخش مستقل هستند.",
                        markup([("✨ زمان‌بندی جمنای","schedule")],
                               [("🚀 زمان‌بندی تست سرعت","q:schedule")],
                               [("🏠 منوی اصلی","home")]))

    async def test_sources(self, update, kind, scope, page=0):
        items = [(key,name) for key,name in active_sources(self.store).items()
                 if key.startswith("v" if scope=="vless" else "s")]
        visible, nav = self.page_rows(items,page,f"test:{kind}:{scope}")
        icon = "🚀" if kind=="q" else "✨"
        rows = [[(f"{icon} {short(name,40)}",f"test:{kind}:source:{key}")] for key,name in visible]
        await self.view(update, f"{icon} <b>انتخاب منبع آزمون</b>\n\n"
                        "یک منبع را انتخاب کنید." if items else "منبع فعالی وجود ندارد.",
                        markup(*rows,nav,[("🔙 بازگشت","q:home" if kind=="q" else "g:home")],
                               [("🏠 منوی اصلی","home")]))

    async def test_source(self, update, kind, key):
        names = active_sources(self.store)
        if key not in names:
            raise ValueError("منبع فعال پیدا نشد.")
        icon = "🚀" if kind=="q" else "✨"
        rows = [[(f"{icon} تست همه پورت‌ها",f"q:mode:{key}" if kind=="q" else f"run:{key}")]]
        if key.startswith("v"):
            pid=int(key[1:])
            rows.append([(f"{icon} انتخاب یک پورت",f"test:{kind}:ports:{pid}:0")])
            if self.store.quality_reference(pid):
                rows.append([(f"{icon} تست DIRECT",f"q:mode:r{pid}" if kind=="q" else f"test:g:direct:{pid}")])
        await self.view(update,f"{icon} <b>{html.escape(names[key])}</b>\n\nنوع انتخاب را مشخص کنید.",
                        markup(*rows,[("🔙 بازگشت",f"test:{kind}:{'vless' if key.startswith('v') else 'subscription'}:0")],
                               [("🏠 منوی اصلی","home")]))

    async def test_ports(self,update,kind,pid,page):
        p=self.store.profile(pid)
        if not p["enabled"]:
            raise ValueError("منبع غیرفعال است.")
        ports=[port for port,enabled in self.store.profile_ports(pid) if enabled]
        visible,nav=self.page_rows(ports,page,f"test:{kind}:ports:{pid}",12)
        icon="🚀" if kind=="q" else "✨"
        buttons=[(f"{icon} {port}",f"q:mode:v{pid}:{port}" if kind=="q" else f"run:v{pid}:{port}") for port in visible]
        await self.view(update,f"{icon} <b>{html.escape(p['name'])}</b>\n\nپورت فعال موردنظر را انتخاب کنید.",
                        markup(*[buttons[i:i+2] for i in range(0,len(buttons),2)],nav,
                               [("🔙 بازگشت",f"test:{kind}:source:v{pid}")],[("🏠 منوی اصلی","home")]))


    async def status(self, update: Update):
        latest=self.store.latest_run()
        quality=self.store.quality_runs(1)
        s=self.store.quality_settings()
        profiles=self.store.profiles()
        subs=self.store.list_subscriptions()
        active=[p for p in profiles if p["enabled"]]
        manager=self.manager
        def version(binary,args):
            try:
                return subprocess.check_output([binary,*args],timeout=3,text=True,stderr=subprocess.DEVNULL).splitlines()[0][:100]
            except (OSError,subprocess.SubprocessError,IndexError):
                return "N/A"
        metrics=await asyncio.to_thread(snapshot,self.store.path)
        xray,chrome=await asyncio.gather(asyncio.to_thread(version,"xray",["version"]),
                                          asyncio.to_thread(version,"google-chrome",["--version"]))
        def interval(v):
            return f"هر {v} دقیقه" if int(v) else "خاموش"
        await self.view(update,
            f"🖥 <b>وضعیت سیستم</b> · v{__version__}\n🟢 ربات فعال\n\n"+metrics+
            f"\n\n⚙️ <b>سرویس‌ها</b>\nSQLite: در دسترس\nXray: {html.escape(xray)}\nChrome: {html.escape(chrome)}\n"
            f"مرورگر ورود: {'باز' if manager and manager.login_active else 'بسته'}\n"
            f"آزمون: {html.escape(manager.current_progress) if manager and manager.running else 'آماده'}\n"
            f"\n🔗 <b>منابع</b>\nکانفیگ فعال: {len(active)}/{len(profiles)}\n"
            f"پورت فعال: {sum(p['active'] for p in active)}\nاشتراک فعال: {sum(x['enabled'] for x in subs)}/{len(subs)}\n"
            f"مرجع DIRECT: {sum(bool(self.store.quality_reference(p['id'])) for p in active)}\n"
            f"\n📅 <b>زمان‌بندی</b>\nجمنای: {interval(self.store.get('SCHEDULE_MINUTES'))}\n"+
            "\n".join(f"{mode.title()}: {interval(s[mode+'_interval'])}" for mode in ("quick","standard","deep"))+
            f"\n\n📊 <b>آخرین گزارش‌ها</b>\nجمنای: {('#'+str(latest['id'])+' · '+latest['state']) if latest else '—'}\n"
            f"سرعت: {('#'+str(quality[0]['id'])+' · '+quality[0]['state']) if quality else '—'}",
            markup([("🔄 تازه‌سازی وضعیت","status")],[("🏠 منوی اصلی","home")]))


    @staticmethod
    def page_rows(items, page, prefix, size=8):
        last = max(0, (len(items)-1)//size)
        page = min(max(0, page), last)
        nav = []
        if page:
            nav.append(("◀️ قبلی", f"{prefix}:{page-1}"))
        nav.append((f"{page+1}/{last+1}", "noop"))
        if page < last:
            nav.append(("بعدی ▶️", f"{prefix}:{page+1}"))
        return items[page*size:(page+1)*size], nav

    async def profile_list(self, update, page=0):
        items = self.store.profiles()
        visible, nav = self.page_rows(items, page, "v:list")
        rows = [[(f"{'🟢' if p['enabled'] else '🔴'} {short(p['name'], 32)} | {p['active']}/{p['total']} پورت",
                  f"v:view:{p['id']}")] for p in visible]
        await self.view(update, f"🔗 <b>مدیریت کانفیگ‌ها</b>\nتعداد: {len(items)}",
                        markup(*rows, nav, [("➕ افزودن کانفیگ", "v:add")],
                               [("🔙 تنظیمات", "settings:home"), ("🏠 منوی اصلی", "home")]))

    async def profile_view(self, update, pid):
        p = self.store.profile(pid)
        await self.view(update,
            f"🔗 <b>{html.escape(p['name'])}</b>\n\n"
            f"{'🟢 فعال' if p['enabled'] else '🔴 غیرفعال'}\n"
            f"🔑 لینک کانفیگ: ثبت شده\n🔌 پورت‌ها: {p['active']} فعال / {p['total']} کل\n"
            f"📍 مرجع DIRECT: {self.store.quality_reference(pid) or 'ثبت نشده'}\n"
            "غیرفعال کردن فقط این منبع را از تست‌ها خارج می‌کند.",
            markup([("📍 تنظیم مرجع DIRECT", f"q:ref:{pid}")],
                   [("📋 مدیریت پورت‌ها", f"v:ports:{pid}:0")],
                   [("➕ افزودن پورت‌ها", f"v:append:{pid}"), ("🔄 جایگزینی پورت‌ها", f"v:replace:{pid}")],
                   [("🗑 حذف پورت‌ها", f"v:remove:{pid}")],
                   [("✏️ تغییر نام", f"v:name:{pid}"), ("🔑 تغییر لینک کانفیگ", f"v:uri:{pid}")],
                   [("🔴 غیرفعال کردن کانفیگ" if p["enabled"] else "🟢 فعال کردن کانفیگ", f"v:toggle:{pid}")],
                   [("🗑 حذف کانفیگ", f"v:confirmdelete:{pid}")],
                   [("🔙 بازگشت", "v:list:0"), ("🏠 منوی اصلی", "home")]))

    async def profile_port_list(self, update, pid, page):
        p = self.store.profile(pid)
        ports = self.store.profile_ports(pid)
        statuses = self.store.latest_port_status(pid, p["revision"])
        visible, nav = self.page_rows(ports, page, f"v:ports:{pid}")
        rows = []
        for port, enabled in visible:
            result = STATUS_ICON.get(statuses.get(port), "⚪")
            row = [(f"{'🟢' if enabled else '🔴'} {port} {result}", f"v:ptoggle:{pid}:{port}:{page}")]
            row.append(("🗑", f"v:confirmport:{pid}:{port}:{page}"))
            rows.append(row)
        await self.view(update,
            f"📋 <b>لیست پورت‌های {html.escape(p['name'])}</b>\n"
            f"🔌 {p['active']} فعال / {len(ports)} کل\n"
            "علامت دوم آخرین نتیجه ثبت‌شده است؛ ⚪ هنوز تست نشده.\n"
            "روی شماره پورت بزنید تا فعال یا غیرفعال شود.",
            markup(*rows, nav, [("🔙 بازگشت", f"v:view:{pid}")], [("🏠 منوی اصلی","home")]))

    async def subscription_list(self, update, page=0):
        items = self.store.list_subscriptions()
        visible, nav = self.page_rows(items, page, "s:list")
        rows = [[(f"{'🟢' if s['enabled'] else '🔴'} {short(sub_name(s), 32)} | {s['nodes']}",
                  f"s:view:{s['id']}")] for s in visible]
        await self.view(update, f"📡 <b>مدیریت اشتراک‌ها</b>\nتعداد: {len(items)}\n"
                        "پورت‌ها از خود کانفیگ‌های اشتراک خوانده می‌شوند.",
                        markup(*rows, nav, [("➕ افزودن لینک اشتراک", "s:add")],
                               [("🔄 تازه‌سازی همه اشتراک‌های فعال", "s:refreshall")],
                               [("🔙 تنظیمات", "settings:home"), ("🏠 منوی اصلی", "home")]))

    def subscription(self, sid):
        sub = next((s for s in self.store.list_subscriptions() if s["id"] == sid), None)
        if sub is None:
            raise ValueError("اشتراک پیدا نشد.")
        return sub

    async def subscription_view(self, update, sid):
        s = self.subscription(sid)
        await self.view(update,
            f"📡 <b>{html.escape(sub_name(s))}</b>\n"
            f"{'🟢 فعال' if s['enabled'] else '🔴 غیرفعال'}\n"
            f"🔗 کانفیگ‌های ذخیره‌شده: {s['nodes']}\n"
            f"آخرین تازه‌سازی: {html.escape(s['updated_at'] or '—')}\n"
            "غیرفعال کردن فقط این اشتراک را از تست‌ها خارج می‌کند.\nلینک حساس نمایش داده نمی‌شود.",
            markup([("📋 مشاهده کانفیگ‌های اشتراک", f"s:nodes:{sid}:0")],
                   [("🔄 تازه‌سازی", f"s:refresh:{sid}"), ("✏️ تغییر نام", f"s:name:{sid}")],
                   [("🔴 غیرفعال کردن اشتراک" if s["enabled"] else "🟢 فعال کردن اشتراک", f"s:toggle:{sid}")],
                   [("🗑 حذف اشتراک", f"s:confirmdelete:{sid}")],
                   [("🔙 بازگشت", "s:list:0"), ("🏠 منوی اصلی", "home")]))

    async def subscription_nodes(self, update, sid, page):
        s = self.subscription(sid)
        nodes = self.store.cached_targets(sid, include_disabled=True)
        visible, nav = self.page_rows(nodes, page, f"s:nodes:{sid}")
        lines = "\n".join(f"🔗 {html.escape(short(t.name, 65))} | {t.port}" for t in visible)
        await self.view(update, f"📋 <b>{html.escape(sub_name(s))}</b>\n"
                        f"تعداد: {len(nodes)}\n\n" + (lines or "هنوز کانفیگی ذخیره نشده است."),
                        markup(nav, [("🔄 تازه‌سازی", f"s:refresh:{sid}")],
                               [("🔙 بازگشت", f"s:view:{sid}")]))

    async def refresh_subscriptions(self, update, subs):
        await update.effective_chat.send_message("🔄 در حال تازه‌سازی اشتراک‌ها…")
        lines = []
        for s in subs:
            try:
                raw = await asyncio.to_thread(fetch_subscription, s["url"])
                nodes, skipped = parse_subscription(raw)
                if not nodes:
                    raise ValueError()
                self.store.save_subscription_targets(s["id"], nodes)
                lines.append(f"✅ {sub_name(s)}: {len(nodes)} کانفیگ؛ ردشده: {skipped}")
            except Exception:
                lines.append(f"⚠️ {sub_name(s)}: تازه‌سازی ناموفق؛ کش قبلی حفظ شد.")
        for i in range(0, len(lines), 10):
            await update.effective_chat.send_message("\n".join(lines[i:i+10]))
        if not lines:
            await update.effective_chat.send_message("اشتراک فعالی وجود ندارد.")

    async def picker(self, update, context, scope, page, scheduled=False):
        items = list(active_sources(self.store).items())
        if scope == "vless":
            items = [(key, name) for key, name in items if key.startswith("v")]
        elif scope == "subscription":
            items = [(key, name) for key, name in items if key.startswith("s")]
        selected = context.user_data.get("selected", [])
        prefix = ("spick" if scheduled else "pick") + ":" + scope
        visible, nav = self.page_rows(items, page, prefix)
        rows = []
        for key, name in visible:
            icon = "🔗" if key.startswith("v") else "📡"
            label = f"{'☑️' if key in selected else '⬜'} {icon} {short(name, 30)}"
            row = [(label, f"choose:{scope}:{key}:{page}:{int(scheduled)}")]
            if not scheduled:
                row.append(("✨ تست", f"run:{key}"))
            rows.append(row)
        if scheduled:
            rows.append([("📅 انتخاب همه کانفیگ‌ها", "schedule:set:vless"),
                         ("📅 انتخاب همه اشتراک‌ها", "schedule:set:subscription")])
            rows.append([("📅 انتخاب هر دو بخش", "schedule:set:all")])
            rows.append([("✅ ذخیره انتخاب‌ها", "schedule:selected")])
        else:
            rows.append([("✨ تست همه این بخش", f"run:{scope}")])
            rows.append([("✨ تست موارد انتخاب‌شده", "run:selected")])
        rows.extend([nav, [("🔄 پاک کردن انتخاب‌ها", f"clear:{scope}:{int(scheduled)}")],
                     [("🔙 بازگشت", "schedule" if scheduled else "g:home")]])
        await self.view(update,
            f"{'📅' if scheduled else '✨'} <b>انتخاب منابع</b>\n"
            f"تعداد انتخاب‌شده: {len(selected)}\nبرای انتخاب چند مورد روی نام‌ها بزنید."+
            ("\n\nانتخاب فعلی:\n"+("\n".join("• "+html.escape(short(active_sources(self.store).get(k,k),48)) for k in selected[:20]) or "هیچ منبعی") if scheduled else ""),
            markup(*rows))

    async def schedule(self, update):
        scope = self.store.schedule_scope()
        names = active_sources(self.store)
        title = {"all": "همه کانفیگ و اشتراک", "vless": "همه کانفیگ‌ها",
                 "subscription": "همه اشتراک‌ها"}.get(scope)
        if title is None:
            title = "، ".join(names.get(k, f"{k} (حذف/غیرفعال)") for k in scope.split(","))
        await self.view(update, "✨ <b>زمان‌بندی جمنای</b>\n\n"
                        f"فاصله اجرا: {self.store.get('SCHEDULE_MINUTES')} دقیقه (۰ = خاموش)\n"
                        f"منابع: {html.escape(short(title, 500))}",
                        markup([("✏️ تغییر فاصله اجرا", "settings:edit:SCHEDULE_MINUTES")],
                               [("📅 انتخاب منابع", "spick:all:0")],
                               [("🔙 زمان‌بندی", "sched:home"), ("🏠 منوی اصلی", "home")]))

    async def start_scope(self, update, scope, port=None):
        await update.effective_chat.send_message("✨ در حال آماده‌سازی خروجی‌های انتخاب‌شده…")
        _, message = await asyncio.to_thread(self.manager.start, scope=scope, port=port)
        await update.effective_chat.send_message(message)
        return await self.gemini_home(update)

    async def settings(self, update: Update, page: int):
        page = max(0, min(page, (len(SETTINGS_KEYS) - 1) // 6))
        keys = SETTINGS_KEYS[page * 6:(page + 1) * 6]
        rows = [[(EDITABLE_SETTINGS[key][0], f"settings:edit:{key}")] for key in keys]
        rows.append([
            ("◀️", f"settings:{max(0, page - 1)}"),
            (f"{page + 1}/{(len(SETTINGS_KEYS) + 5)//6}", "noop"),
            ("▶️", f"settings:{min((len(SETTINGS_KEYS)-1)//6, page+1)}"),
        ])
        rows.append([("🏠 منوی اصلی", "home")])
        values = "\n".join(
            f"• {html.escape(EDITABLE_SETTINGS[k][0])}: <code>{html.escape(self.store.get(k))}</code>"
            for k in keys)
        await self.view(update, "⚙️ <b>تنظیمات جمنای</b>\n\n" + values +
                        "\n\nبرای تغییر، روی دکمه همان گزینه بزنید. همه تغییرها پایدارند.",
                        markup(*rows))

    async def login(self, update: Update):
        await self.view(update,
            "🔐 <b>ورود تصویری به Google</b>\n\n"
            "۱) از ربات «بازکردن مرورگر» را بزنید.\n"
            "۲) از لپ‌تاپتان این SSH Tunnel را اجرا کنید:\n"
            "<code>ssh -L 6080:127.0.0.1:6080 root@YOUR_SERVER_IP</code>\n"
            "۳) در مرورگر لپ‌تاپ <code>http://127.0.0.1:6080/vnc.html</code> را باز کنید.\n"
            "۴) خودتان به Google وارد شوید و وضعیت Gemini را ببینید.\n"
            "۵) «بستن و ذخیره نشست» را بزنید، بعد تست‌ها را شروع کنید.\n\n"
            "🔒 پورت ۶۰۸۰ فقط روی localhost سرور منتشر شده.\n"
            "⚠️ در صورت نمایش «Review service restriction»، ابتدا مشکل رسمی حساب را حل کنید.",
            markup(
                [("🟢 بازکردن مرورگر", "login:open")],
                [("🔴 بستن و ذخیره نشست", "login:close")],
                [("🏠 منوی اصلی", "home")]))

    async def reports(self, update: Update, run_id: int | None = None,
                      group: str = "all", page: int = 0):
        run=self.store.run(run_id) if run_id else self.store.latest_run()
        if not run:
            return await self.view(update,"هنوز گزارشی ثبت نشده است.",markup([("🏠 منوی اصلی","home")]))
        rows=self.store.run_entries(run["id"])
        stats=summary(run,rows)
        text=(f"✨ <b>گزارش جمنای #{run['id']}</b>\n"
              f"وضعیت: {html.escape(run['state'])}\nشروع: {html.escape(run['started_at'])}\n"
              f"تست‌شده: {stats.done}/{stats.total}\n\n✅ سالم: {stats.ok}\n"
              f"🚫 محدودیت منطقه‌ای: {stats.blocked}\n⚠️ بررسی: {stats.review}\n⚪ تست‌نشده: {stats.pending}\n")
        chunks=[text]
        source=None
        for row in sorted(rows,key=lambda x:(x.get("source_key",""),x["sequence"])):
            key=row.get("source_key","")
            label=html.escape(short(row.get("source_name") or "گزارش قبلی",48))
            header=f"\n🔗 <b>{label}</b>\n" if source!=key else ""
            suffix=" · DIRECT" if row["name"].endswith(" [DIRECT]") else (" · "+html.escape(short(row["name"],55)) if key.startswith("s") else "")
            line=f"{STATUS_ICON.get(row['status'],'⚪')} <code>{row['port']}</code>{suffix} · {html.escape(row['status'])} ({row['attempts']})\n"
            if len(chunks[-1])+len(header)+len(line)>3000:
                chunks.append(f"✨ گزارش جمنای #{run['id']} — ادامه\n🔗 <b>{label}</b>\n"+line)
            else:
                chunks[-1]+=header+line
            source=key
        if len(chunks)==1:
            return await self.view(update,chunks[0],report_buttons("g",run["id"],rows))
        await self.view(update,chunks[0])
        for i,chunk in enumerate(chunks[1:],1):
            kb=report_buttons("g",run["id"],rows) if i==len(chunks)-1 else None
            try:
                await update.effective_chat.send_message(chunk,parse_mode="HTML",reply_markup=kb)
            except BadRequest:
                if not has_custom(kb):
                    raise
                disable_custom()
                await update.effective_chat.send_message(chunk,parse_mode="HTML",reply_markup=plain_markup(kb))


    async def report_sources(self, update, run_id, page):
        rows = self.store.run_entries(run_id)
        names = {}
        for r in rows:
            key = r.get("source_key") or "legacy"
            names.setdefault(key, r.get("source_name") or "گزارش قدیمی")
        visible, nav = self.page_rows(list(names.items()), page, f"reports:sources:{run_id}")
        buttons = [[(f"📋 {short(name, 40)} ({key})", f"reports:list:{run_id}:all~{key}:0")]
                   for key, name in visible]
        await self.view(update, "📊 <b>فیلتر گزارش بر اساس منبع</b>",
                        markup(*buttons, nav, [("📋 همه منابع", f"reports:list:{run_id}:all:0")]))

    async def history(self, update: Update, page=0):
        page=max(0,page)
        runs=self.store.history(11,page*10)
        rows=[[(f"📊 #{r['id']} · {r['started_at'][:10]} · {r['completed']}/{r['total']}",
                f"reports:view:{r['id']}")] for r in runs[:10]]
        nav=[]
        if page:
            nav.append(("◀️ قبلی",f"reports:history:{page-1}"))
        if len(runs)>10:
            nav.append(("بعدی ▶️",f"reports:history:{page+1}"))
        await self.view(update,"📚 <b>تاریخچه جمنای</b>\nگزارش موردنظر را انتخاب کنید.",
                        markup(*rows,nav,[("🔙 آخرین گزارش","reports"),("🏠 منوی اصلی","home")]))


    async def send_csv(self, update: Update, run_id: int | None = None):
        run = self.store.run(run_id) if run_id else self.store.latest_run()
        if not run:
            await update.effective_chat.send_message("گزارشی موجود نیست.")
            return
        buffer = io.StringIO()
        fieldnames = ["sequence", "source_key", "source_name", "name", "port", "status", "detail", "attempts", "created_at"]
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(self.store.run_entries(run["id"]))
        document = io.BytesIO(buffer.getvalue().encode("utf-8-sig"))
        document.name = f"guardian-run-{run['id']}.csv"
        await update.effective_chat.send_document(
            document=document, filename=document.name,
            caption=f"📊 گزارش جمنای #{run['id']}")

    async def send_latest_photo(self, update: Update, run_id: int | None = None,
                                sequence: int | None = None):
        run = self.store.run(run_id) if run_id else self.store.latest_run()
        if not run:
            await update.effective_chat.send_message("هنوز تصویری نیست.")
            return
        images = [r for r in self.store.run_entries(run["id"]) if eligible(r,"g") and safe_photo(r.get("screenshot"))]
        if not images:
            await update.effective_chat.send_message("در این گزارش تصویری ذخیره نشده.")
            return
        image = next((r for r in images if r["sequence"] == sequence), None) if sequence else images[-1]
        if image is None:
            await update.effective_chat.send_message("تصویر انتخاب‌شده وجود ندارد.")
            return
        try:
            with open(image["screenshot"], "rb") as f:
                await update.effective_chat.send_photo(
                    photo=f, caption=f"📸 {image.get('source_name', '')} | {image['name']} | {image['port']} | {image['status']}")
        except OSError:
            await update.effective_chat.send_message("تصویر روی دیسک پیدا نشد.")

    async def prompt(self, update: Update, context, field: str, text: str):
        context.user_data["pending"] = field
        await update.effective_chat.send_message(
            text + "\n\nبرای لغو /cancel را بزنید.", parse_mode="HTML")

    async def button(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.allowed(update):
            return
        query = update.callback_query
        action = query.data or ""
        await query.answer()
        if action != "noop":
            context.user_data.pop("pending", None)
            context.user_data.pop("new_profile", None)
            if not action.startswith("v:apply:"):
                context.user_data.pop("port_confirmation", None)
        if action in {"home", "schedule"}:
            context.user_data.pop("selected", None)
            context.user_data.pop("selection_tag", None)
        if not action.startswith("retry:"):
            context.user_data.pop("retry",None)
        if action == "home":
            context.user_data.pop("qtag", None)
            context.user_data.pop("qselected", None)
        if action == "noop":
            return
        if action == "home":
            return await self.home(update)
        if action == "g:home":
            return await self.gemini_home(update)
        if action == "settings:home":
            return await self.settings_menu(update)
        if action == "sched:home":
            clear_navigation(context)
            return await self.schedule_menu(update)
        if action.startswith(("groups:","retry:","evidence:")):
            try:
                parts=action.split(":")
                if parts[0]=="groups":
                    _,kind,group=parts
                    if group=="photo_toggle" and kind=="g":
                        self.store.set("SCREENSHOT_SEND","on_error" if self.store.get("SCREENSHOT_SEND")=="none" else "none")
                        group="photos"
                    return await self.grouped_settings(update,kind,group)
                if parts[0]=="retry":
                    _,kind,rid,op,page=parts
                    return await self.retry_panel(update,context,kind,int(rid),op,int(page))
                _,rid,op,page=parts
                return await self.evidence_panel(update,int(rid),op,int(page))
            except (ValueError,IndexError,KeyError) as exc:
                await update.effective_chat.send_message(f"⚠️ {short(str(exc),150)}")
                return
        if action.startswith("test:"):
            try:
                _,kind,op,*args = action.split(":")
                if kind not in {"q","g"}:
                    raise ValueError("نوع آزمون نامعتبر.")
                if op in {"vless","subscription"}:
                    return await self.test_sources(update,kind,op,int(args[0]))
                if op=="source":
                    return await self.test_source(update,kind,args[0])
                if op=="ports":
                    return await self.test_ports(update,kind,int(args[0]),int(args[1]))
                if op=="direct" and kind=="g":
                    target=direct_target(self.store,int(args[0]))
                    _,message=await asyncio.to_thread(self.manager.start,targets=[target])
                    await update.effective_chat.send_message(message)
                    return
                raise ValueError("گزینه نامعتبر.")
            except (ValueError,IndexError) as exc:
                await update.effective_chat.send_message(f"⚠️ {short(str(exc),150)}")
                return
        if action == "status":
            return await self.status(update)
        if action == "login":
            return await self.login(update)
        if action == "login:open":
            _, message = await asyncio.to_thread(self.manager.start_login)
            await update.effective_chat.send_message(message)
            return await self.login(update)
        if action == "login:close":
            message = await asyncio.to_thread(self.manager.stop_login)
            await update.effective_chat.send_message(message)
            return await self.login(update)
        if action.startswith("q:"):
            try:
                return await self.quality_button(update, context, action)
            except (ValueError, OverflowError) as exc:
                await update.effective_chat.send_message(f"⚠️ {short(str(exc), 180)}")
                return
        if action.startswith(("v:", "s:", "pick:", "spick:", "choose:", "clear:", "schedule:", "run:")) or action == "schedule":
            if action != "run:stop":
                try:
                    return await self.source_button(update, context, action)
                except (ValueError, OverflowError) as exc:
                    await update.effective_chat.send_message(f"⚠️ {short(str(exc), 180)}")
                    return await self.home(update)
        if action == "run:stop":
            message = self.manager.stop()
            await update.effective_chat.send_message(message)
            return await self.home(update)
        if action == "reports":
            return await self.reports(update)
        if action == "reports:history" or action.startswith("reports:history:"):
            return await self.history(update,int(action.rsplit(":",1)[1]) if action.count(":")==2 else 0)
        if action.startswith("reports:sources:"):
            _, _, rid, page = action.split(":")
            return await self.report_sources(update, int(rid), int(page))
        if action.startswith("reports:list:"):
            fields = action.split(":")
            if len(fields) == 5:
                return await self.reports(update, int(fields[2]), fields[3], int(fields[4]))
        if action.startswith("reports:view:"):
            return await self.reports(update, int(action.rsplit(":", 1)[1]))
        if action == "reports:csv":
            return await self.send_csv(update)
        if action.startswith("reports:csv:"):
            return await self.send_csv(update, int(action.rsplit(":", 1)[1]))
        if action == "reports:photo":
            return await self.send_latest_photo(update)
        if action.startswith("reports:image:"):
            _, _, run_id, sequence = action.split(":")
            return await self.send_latest_photo(update, int(run_id), int(sequence))
        if action.startswith(("ports:", "sources")):
            return await self.home(update)
        if action.startswith("settings:"):
            sub = action.split(":")
            if len(sub) == 2 and sub[1].isdigit():
                return await self.grouped_settings(update,"g")
            if len(sub) == 3 and sub[1] == "edit" and sub[2] in EDITABLE_SETTINGS:
                key = sub[2]
                title, desc = EDITABLE_SETTINGS[key]
                return await self.prompt(
                    update, context, "settings." + key,
                    f"{html.escape(title)}\n{html.escape(desc)}\n"
                    f"مقدار فعلی: <code>{html.escape(self.store.get(key))}</code>")
        await query.message.reply_text("دستور ناشناخته؛ /start")

    async def source_button(self, update, context, action):
        parts = action.split(":")
        kind = parts[0]
        if kind in {"pick", "spick"}:
            scope, page = parts[1], int(parts[2])
            tag = (kind, scope)
            if context.user_data.get("selection_tag") != tag:
                saved = self.store.schedule_scope() if kind == "spick" else ""
                names=active_sources(self.store)
                context.user_data["selected"] = ([k for k in names if saved=="all" or
                    (saved=="vless" and k.startswith("v")) or (saved=="subscription" and k.startswith("s"))]
                    if saved in {"all","vless","subscription"} else [k for k in saved.split(",") if k in names])
                context.user_data["selection_tag"] = tag
            return await self.picker(update, context, scope, page, kind == "spick")
        if kind == "choose":
            _, scope, key, page, scheduled = parts
            tag = ("spick" if scheduled == "1" else "pick", scope)
            if context.user_data.get("selection_tag") != tag:
                context.user_data["selected"] = []
                context.user_data["selection_tag"] = tag
            if key not in active_sources(self.store):
                raise ValueError("منبع فعال نیست.")
            selected = context.user_data.setdefault("selected", [])
            if key in selected:
                selected.remove(key)
            else:
                selected.append(key)
            return await self.picker(update, context, scope, int(page), scheduled == "1")
        if kind == "clear":
            _, scope, scheduled = parts
            context.user_data["selected"] = []
            return await self.picker(update, context, scope, 0, scheduled == "1")
        if kind == "run":
            scope = parts[1]
            if scope == "selected":
                scope = ",".join(context.user_data.get("selected", []))
                if not scope:
                    raise ValueError("ابتدا منابع را انتخاب کنید.")
            port = int(parts[2]) if len(parts) > 2 else None
            context.user_data.pop("selected", None)
            context.user_data.pop("selection_tag", None)
            return await self.start_scope(update, scope, port)
        if kind == "schedule":
            if len(parts) == 1:
                return await self.schedule(update)
            scope = parts[2] if parts[1] == "set" else ",".join(context.user_data.get("selected", []))
            if not scope:
                raise ValueError("ابتدا منابع را انتخاب کنید.")
            self.store.set_schedule_scope(scope)
            context.user_data.pop("selected", None)
            context.user_data.pop("selection_tag", None)
            return await self.schedule(update)
        op = parts[1]
        if kind == "v":
            if op == "list":
                return await self.profile_list(update, int(parts[2]))
            if op == "add":
                context.user_data.pop("new_profile", None)
                return await self.prompt(update, context, "v.newname", "✏️ نام کانفیگ جدید را وارد کنید.")
            pid = int(parts[2])
            self.store.profile(pid)
            if op == "view":
                return await self.profile_view(update, pid)
            if op == "ports":
                return await self.profile_port_list(update, pid, int(parts[3]))
            if op in {"append", "replace", "remove", "test", "name", "uri"}:
                prompts = {"append": "➕ پورت یا رنج جدید را وارد کنید.",
                           "replace": "🔄 فهرست کامل پورت‌های جدید را وارد کنید؛ قبل از جایگزینی تأیید گرفته می‌شود.",
                           "remove": "🗑 پورت یا رنج مورد حذف را وارد کنید.",
                           "test": "🧪 شماره یک پورت فعال را وارد کنید.",
                           "name": "✏️ نام جدید کانفیگ را وارد کنید.",
                           "uri": "🔑 لینک کامل VLESS جدید را وارد کنید."}
                return await self.prompt(update, context, f"v.{op}.{pid}", prompts[op])
            if op == "toggle":
                self.store.edit_profile(pid, op)
                return await self.profile_view(update, pid)
            if op == "confirmdelete":
                return await self.view(update, "🗑 کانفیگ و پورت‌های آن حذف شوند؟ تاریخچه حفظ می‌شود.",
                    markup([("✅ حذف", f"v:delete:{pid}"), ("❌ انصراف", f"v:view:{pid}")]))
            if op == "delete":
                self.store.edit_profile(pid, "delete")
                return await self.profile_list(update)
            if op == "confirmport":
                port, page = map(int, parts[3:5])
                return await self.view(update, f"🗑 پورت {port} حذف شود؟",
                    markup([("✅ حذف", f"v:pdelete:{pid}:{port}:{page}"),
                            ("❌ انصراف", f"v:ports:{pid}:{page}")]))
            if op in {"ptoggle", "pdelete"}:
                port, page = map(int, parts[3:5])
                self.store.edit_profile_ports(pid, "toggle" if op == "ptoggle" else "remove", [port])
                return await self.profile_port_list(update, pid, page)
            if op == "apply":
                token = parts[3]
                pending = context.user_data.get("port_confirmation")
                if not pending or pending["pid"] != pid or pending["token"] != token:
                    raise ValueError("تأیید منقضی شده است.")
                context.user_data.pop("port_confirmation", None)
                self.store.edit_profile_ports(pid, pending["op"], pending["ports"], pending["previous"])
                await update.effective_chat.send_message("✅ فهرست پورت‌ها به‌روز شد.")
                return await self.profile_view(update, pid)
        if kind == "s":
            if op == "list":
                return await self.subscription_list(update, int(parts[2]))
            if op == "add":
                return await self.prompt(update, context, "s.add", "📡 لینک HTTP(S) اشتراک را وارد کنید.")
            if op == "refreshall":
                await self.refresh_subscriptions(update, [s for s in self.store.list_subscriptions() if s["enabled"]])
                return await self.subscription_list(update)
            sid = int(parts[2])
            s = self.subscription(sid)
            if op == "view":
                return await self.subscription_view(update, sid)
            if op == "nodes":
                return await self.subscription_nodes(update, sid, int(parts[3]))
            if op == "refresh":
                await self.refresh_subscriptions(update, [s])
                return await self.subscription_view(update, sid)
            if op == "name":
                return await self.prompt(update, context, f"s.name.{sid}", "✏️ نام اشتراک را وارد کنید.")
            if op == "toggle":
                self.store.edit_subscription(sid, op)
                return await self.subscription_view(update, sid)
            if op == "confirmdelete":
                return await self.view(update, "🗑 اشتراک حذف شود؟ تاریخچه حفظ می‌شود.",
                    markup([("✅ حذف", f"s:delete:{sid}"), ("❌ انصراف", f"s:view:{sid}")]))
            if op == "delete":
                self.store.remove_subscription(sid)
                return await self.subscription_list(update)
        raise ValueError("دستور ناشناخته؛ /start")

    async def input(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.allowed(update):
            return
        value = (update.message.text or "").strip()
        if value in NAVIGATION or value in LEGACY_NAVIGATION or value in NAV_ALIASES:
            return await self.navigate(update, context, NAVIGATION.get(value) or LEGACY_NAVIGATION.get(value) or NAV_ALIASES[value])
        pending = context.user_data.get("pending")
        if not pending:
            return await self.home(update)
        if pending.startswith("q."):
            return await self.quality_input(update, context, pending, value)
        secret = pending in {"v.newuri", "s.add"} or pending.startswith("v.uri.")
        if secret:
            try:
                await update.message.delete()
            except Exception:
                pass
        try:
            if pending == "v.newname":
                context.user_data["new_profile"] = {"name": clean_name(value)}
                return await self.prompt(update, context, "v.newuri", "🔑 لینک کامل VLESS را وارد کنید.")
            if pending == "v.newuri":
                context.user_data["new_profile"]["uri"] = validate_vless(value)
                return await self.prompt(update, context, "v.newports",
                    "🔌 فهرست پورت‌ها یا رنج‌ها؛ مثال 2001-2005,21001 یا هر رنج در یک خط.")
            if pending == "v.newports":
                data = context.user_data["new_profile"]
                pid = self.store.create_profile(data["name"], data["uri"], parse_ports(value))
                context.user_data.pop("new_profile", None)
                context.user_data.pop("pending", None)
                await update.effective_chat.send_message("✅ کانفیگ ثبت شد.")
                return await self.profile_view(update, pid)
            if pending.startswith("v."):
                _, op, raw_id = pending.split(".")
                pid = int(raw_id)
                self.store.profile(pid)
                if op in {"replace", "remove"}:
                    import secrets
                    ports = parse_ports(value)
                    token = secrets.token_hex(4)
                    context.user_data["port_confirmation"] = {"pid": pid, "op": op,
                        "ports": ports, "previous": self.store.profile_ports(pid), "token": token}
                    context.user_data.pop("pending", None)
                    label = "جایگزین" if op == "replace" else "حذف"
                    return await self.view(update, f"🔄 {len(ports)} پورت {label} شوند؟",
                        markup([("✅ تأیید", f"v:apply:{pid}:{token}"),
                                ("❌ انصراف", f"v:view:{pid}")]))
                if op == "append":
                    self.store.edit_profile_ports(pid, "add", parse_ports(value))
                elif op == "test":
                    port = int(value)
                    if not 1 <= port <= 65535:
                        raise ValueError("شماره پورت نامعتبر.")
                    context.user_data.pop("pending", None)
                    return await self.start_scope(update, f"v{pid}", port)
                elif op in {"name", "uri"}:
                    self.store.edit_profile(pid, op, value)
                else:
                    raise ValueError("فرم نامعتبر.")
                context.user_data.pop("pending", None)
                await update.effective_chat.send_message("✅ تغییرات ثبت شد.")
                return await self.profile_view(update, pid)
            if pending == "s.add":
                url = await asyncio.to_thread(validate_subscription_url, value)
                if len(self.store.list_subscriptions()) >= 20:
                    raise ValueError("حداکثر ۲۰ اشتراک مجاز است.")
                self.store.add_subscription(url)
                context.user_data.pop("pending", None)
                return await self.subscription_list(update)
            if pending.startswith("s.name."):
                sid = int(pending.split(".")[-1])
                self.store.edit_subscription(sid, "name", value)
                context.user_data.pop("pending", None)
                return await self.subscription_view(update, sid)
            if pending.startswith("settings."):
                key = pending.split(".", 1)[1]
                parsed = validate_setting(key, value)
                self.store.set(key, parsed)
                context.user_data.pop("pending", None)
                await update.effective_chat.send_message(f"✅ {EDITABLE_SETTINGS[key][0]} = {parsed}")
                if key == "SCHEDULE_MINUTES":
                    return await self.schedule(update)
                group=next((g for g,(_,keys) in G_GROUPS.items() if key in keys),None)
                return await self.grouped_settings(update,"g",group)
            raise ValueError("فرم منقضی شده است.")
        except (ValueError, OverflowError) as exc:
            text = "لینک نامعتبر است." if secret else short(str(exc), 180)
            await update.effective_chat.send_message(f"⚠️ {text}\nدوباره تلاش کنید یا /cancel.")

    async def cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.allowed(update):
            return
        for key in ("pending", "new_profile", "port_confirmation", "selected", "selection_tag", "qtag", "qselected"):
            context.user_data.pop(key, None)
        await update.message.reply_text("✅ عملیات لغو شد.")
        await self.home(update)

    async def error_handler(self, update: object, context: ContextTypes.DEFAULT_TYPE):
        # Exception details might contain subscription tokens; log class only.
        log.error("Telegram handler failed: %s", type(context.error).__name__)
        if isinstance(update, Update) and update.effective_chat:
            try:
                await update.effective_chat.send_message(
                    "⚠️ خطای داخلی رخ داد. گزارش‌های ذخیره‌شده محفوظ‌اند؛ /start")
            except Exception:
                pass

    def run(self):
        self.app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)
