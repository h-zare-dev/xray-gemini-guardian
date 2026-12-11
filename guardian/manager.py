"""Single-flight background runner. All production routing stays untouched."""
from __future__ import annotations

import asyncio
import collections
import logging
import io
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from .telegram_ui import has_custom, plain_markup, disable_custom
from .visual_reports import quality_images, gemini_images
from .telegram_ui import markup as report_markup
import threading
import time
from pathlib import Path

from .checker import ACCOUNT_STATES, BrowserChecker
from .config import REPORT_DIR
from .reporting import STATUS_ICON, bucket, full_report_chunks, progress_message, summary
from .profiles import select_targets
from .lifecycle import keep_error_photo, scheduled_scope
from .report_menu import report_buttons
from .quality import (MODES, quality_targets, planned_mb, measure, quality_line,
                      target_identity, degradation, fmt, quality_summary, quality_report_chunks)
from .storage import Store

log = logging.getLogger(__name__)


class RunManager:
    def __init__(self, store: Store, bot, admin_ids: tuple[int, ...], loop: asyncio.AbstractEventLoop):
        self.store = store
        self.bot = bot
        self.admin_ids = admin_ids
        self.loop = loop
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._login_proc = None
        self._last_scheduled = 0.0
        self._quality_scheduled = {}
        self._quality_kind = None
        self.current_progress = ""

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def login_active(self) -> bool:
        return bool(self._login_proc and self._login_proc.poll() is None)

    async def _send_text_to_admins(self, message: str, markup=None):
        async def send(admin_id):
            try:
                return await self.bot.send_message(chat_id=admin_id,text=message,**({"reply_markup":markup} if markup else {}))
            except BadRequest:
                if not has_custom(markup):
                    raise
                disable_custom()
                return await self.bot.send_message(chat_id=admin_id,text=message,reply_markup=plain_markup(markup))
        results=await asyncio.gather(*(send(a) for a in self.admin_ids),return_exceptions=True)
        for admin_id, result in zip(self.admin_ids, results):
            if isinstance(result, BaseException):
                log.warning("Telegram text delivery failed for admin %d: %s",
                            admin_id, type(result).__name__)

    async def _send_photo_to_admins(self, image: str, caption: str):
        async def send_one(admin_id: int):
            # A separate file object is needed for each concurrent upload.
            with open(image, "rb") as photo:
                await self.bot.send_photo(chat_id=admin_id, photo=photo,
                                          caption=caption[:1024])

        results = await asyncio.gather(
            *(send_one(admin_id) for admin_id in self.admin_ids),
            return_exceptions=True,
        )
        for admin_id, result in zip(self.admin_ids, results):
            if isinstance(result, BaseException):
                log.warning("Telegram photo delivery failed for admin %d: %s",
                            admin_id, type(result).__name__)

    def tell(self, message: str, markup=None):
        try:
            asyncio.run_coroutine_threadsafe(
                self._send_text_to_admins(message, markup), self.loop
            ).result(timeout=15)
        except Exception:
            # Audit persists in SQLite even if Telegram delivery fails.
            pass

    async def _update_progress(self, messages, text):
        async def one(admin_id):
            try:
                mid = messages.get(admin_id)
                if mid:
                    await self.bot.edit_message_text(chat_id=admin_id,message_id=mid,text=text,reply_markup=report_markup([("🛑 توقف تست","run:stop")]) if not text.startswith("🏁") else None)
                else:
                    msg = await self.bot.send_message(chat_id=admin_id,text=text,reply_markup=report_markup([("🛑 توقف تست","run:stop")]) if not text.startswith("🏁") else None)
                    messages[admin_id]=msg.message_id
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    messages.pop(admin_id,None)
            except Exception:
                # A deleted/expired progress message is recreated next time.
                messages.pop(admin_id,None)
        await asyncio.gather(*(one(a) for a in self.admin_ids))

    def progress(self, messages, text):
        self.current_progress = "\n".join(text.splitlines()[:2])[:160]
        try:
            asyncio.run_coroutine_threadsafe(self._update_progress(messages,text),self.loop).result(timeout=15)
        except Exception:
            pass

    async def _send_chart(self, data, caption):
        async def one(admin_id):
            try:
                image=io.BytesIO(data)
                image.name="report.png"
                await self.bot.send_photo(chat_id=admin_id,photo=image,caption=caption)
            except Exception as exc:
                log.warning("Chart delivery failed: %s",type(exc).__name__)
        await asyncio.gather(*(one(a) for a in self.admin_ids))

    def charts(self, images, caption):
        try:
            for i,data in enumerate(images,1):
                asyncio.run_coroutine_threadsafe(self._send_chart(data,f"{caption} | {i}"),self.loop).result(timeout=45)
        except Exception as exc:
            log.warning("Chart rendering/delivery failed: %s",type(exc).__name__)

    def send_photo(self, image: str, caption: str):
        try:
            asyncio.run_coroutine_threadsafe(
                self._send_photo_to_admins(image, caption), self.loop
            ).result(timeout=45)
        except Exception:
            pass

    def start(self, targets=None, scope=None, port=None, scheduled=False) -> tuple[bool, str]:
        with self._lock:
            if self.login_active:
                return False, "🔐 ابتدا پنجره ورود به Google را ببندید."
            if self.running:
                return False, "⏳ یک آزمون در حال اجراست."
            warnings = []
            try:
                scope = scope or self.store.schedule_scope()
                if scheduled:
                    scope = scheduled_scope(self.store,scope,warnings)
                selected = (list(targets) if targets is not None else
                            select_targets(self.store, scope, port,
                                           warnings=warnings))
            except ValueError as exc:
                return False, str(exc)
            if not selected:
                return False, "هیچ خروجی برای تست انتخاب نشده است."
            self._stop.clear()
            self._quality_kind = None
            self._thread = threading.Thread(target=self._run, args=(selected, warnings),
                                            daemon=True, name="guardian-audit")
            self._thread.start()
            return True, f"🧪 تست {len(selected)} خروجی شروع شد."

    def start_quality(self, mode, scope, port=None, reference_only=False, targets=None, scheduled=False):
        if mode not in MODES:
            return False, "نوع تست سرعت نامعتبر."
        with self._lock:
            if self.running or self.login_active:
                return False, "⏳ ابتدا آزمون جاری یا مرورگر ورود را ببندید."
            settings = self.store.quality_settings()
            warnings = []
            try:
                if scheduled:
                    scope=scheduled_scope(self.store,scope,warnings)
                if reference_only:
                    from .profiles import ScopedTarget
                    if not scope.startswith("v"):
                        raise ValueError("مرجع فقط برای VLESS است.")
                    p = self.store.profile(int(scope[1:]))
                    ref = self.store.quality_reference(p["id"])
                    if not p["enabled"] or ref is None:
                        raise ValueError("ابتدا پورت مرجع DIRECT را ثبت و کانفیگ را فعال کنید.")
                    selected = [(ScopedTarget(p["name"], p["uri"], ref, scope, p["name"], p["revision"]), True)]
                else:
                    selected = quality_targets(self.store, scope, port, settings, warnings, selected=targets)
                if not selected:
                    raise ValueError("هیچ پورتی انتخاب نشده است.")
                mb = planned_mb(mode, settings, len(selected))
                if mb > settings["max_run_mb"]:
                    raise ValueError(f"حجم برنامه‌ریزی‌شده {mb} MB بیش از سقف {settings['max_run_mb']} MB است.")
            except (ValueError, OverflowError) as exc:
                return False, str(exc)
            self._stop.clear()
            self._quality_kind = mode
            self._thread = threading.Thread(target=self._run_quality,
                args=(mode, scope, selected, settings, warnings),
                daemon=True, name="guardian-quality")
            self._thread.start()
            return True, f"🧪 {mode.upper()} | {len(selected)} خروجی | حجم انتقال برنامه‌ریزی‌شده: {mb} MB"

    def _run_quality(self, mode, scope, targets, settings, warnings):
        rid = self.store.begin_quality(mode, scope, settings, targets)
        engine = self.store.settings()
        state = "completed"
        done = 0
        reference_metrics = {}
        progress_messages = {}
        try:
            self.progress(progress_messages, f"🚀 تست سرعت #{rid} | {mode.upper()} | 0/{len(targets)}")
            for message in warnings:
                self.tell(message)
            for i, (target, ref) in enumerate(targets, 1):
                if self._stop.is_set():
                    state = "stopped"
                    break
                try:
                    status, metrics = measure(target, mode, settings, engine, self._stop.is_set)
                except Exception as exc:
                    status, metrics = "FAILED", {"error": type(exc).__name__}
                if ref:
                    reference_metrics[target.source_key] = metrics
                elif target.source_key in reference_metrics:
                    reference = reference_metrics[target.source_key]
                    baseline = reference.get("median_ms")
                    current = metrics.get("median_ms")
                    metrics["reference_delay_ms"] = baseline
                    metrics["reference_delta_ms"] = round(current-baseline, 2) if current is not None and baseline is not None else None
                    for field in ("jitter_ms", "down_mbps", "up_mbps", "udp_loss_pct"):
                        metrics["reference_"+field] = reference.get(field)
                self.store.save_quality(rid, i, status, metrics)
                row = {"source_key": target.source_key, "source_name": target.source_name,
                       "name": target.name, "port": target.port, "reference": ref, "status": status, **metrics}
                done += 1
                message = f"🚀 تست سرعت #{rid}\nپیشرفت: {i}/{len(targets)}\n\n" + quality_line(row, settings, mode)
                if "reference_delta_ms" in metrics:
                    message += "\nΔ DIRECT: " + fmt(metrics["reference_delta_ms"], "ms")
                self.progress(progress_messages, message)
                previous = self.store.quality_previous(target_identity(target), rid, mode)
                if status in {"OK", "PARTIAL"} and degradation(previous, metrics, settings["delay_warn_ms"]):
                    self.tell(f"⚠️ افت تکرارشونده تأخیر | {target.source_name} | {target.port} | "
                              + fmt(metrics.get("median_ms"), "ms"))
                if self._stop.is_set() or status == "STOPPED":
                    state = "stopped"
                    break
                if i < len(targets) and self._stop.wait(settings["pause"]):
                    state = "stopped"
                    break
        except Exception as exc:
            state = "error"
            log.warning("Quality run failed: %s", type(exc).__name__)
        finally:
            self.store.finish_quality(rid, state)
            rows = self.store.quality_rows(rid)
            counts = collections.Counter(r["status"] for r in rows)
            self.progress(progress_messages,f"🏁 #{rid} | {mode.upper()} | {state} | {done}/{len(targets)}")
            self.charts(quality_images(rows,rid,mode,settings),f"📊 Quality #{rid} / {mode.upper()}")
            self.tell(f"🚀 گزارش سرعت #{rid}\nنوع: {mode.upper()}\nوضعیت: {state}\n\n"
                      f"تست‌شده: {done}/{len(targets)}\n"
                      f"✅ کامل: {counts['OK']}\n🟡 ناقص: {counts['PARTIAL']}\n"
                      f"🔴 ناموفق: {counts['FAILED']}\n⚪ تست‌نشده: {counts['NOT_TESTED']}\n"
                      f"⏹ متوقف: {counts['STOPPED']}\n\n"
                      +quality_summary(rows,settings)+
                      "\nDelay زمان درخواست HTTPS است، نه پینگ ICMP. رنگ‌ها بر اساس آستانه‌های ثبت‌شده‌اند، نه فاصله جغرافیایی.",
                      report_buttons("q",rid,rows,settings))

    def maybe_schedule_quality(self):
        settings = self.store.quality_settings()
        now = time.monotonic()
        # Initialize all clocks without firing a run after container restart.
        for mode in MODES:
            self._quality_scheduled.setdefault(mode, now)
        if self.running or self.login_active:
            return False
        for mode in MODES:
            interval = settings[f"{mode}_interval"]
            if not interval or now-self._quality_scheduled[mode] < interval*60:
                continue
            self._quality_scheduled[mode] = now
            started, message = self.start_quality(mode, settings["scope"],scheduled=True)
            if not started:
                self.tell(message)
            return started
        return False

    def stop(self):
        if self.running:
            self._stop.set()
            return "⏹ درخواست توقف ثبت شد. تست جاری تکمیل و سپس متوقف می‌شود."
        return "هیچ آزمونی در حال اجرا نیست."

    def _run(self, targets, warnings=()):
        settings = self.store.settings()
        run_id = self.store.begin_run(len(targets), targets)
        folder = REPORT_DIR / f"run_{run_id:06d}"
        checker = BrowserChecker(settings, folder)
        state, note = "completed", ""
        bucket_counts = collections.Counter()
        messages={}
        try:
            self.progress(messages,f"✨ تست جمنای #{run_id}\nپیشرفت: 0/{len(targets)}")
            for warning in warnings:
                self.tell(warning)
            for index, target in enumerate(targets, 1):
                if self._stop.is_set():
                    state, note = "stopped", "Stopped by administrator"
                    break
                result = keep_error_photo(folder,index,target.port,checker.probe(target, index, self._stop.is_set))
                if result.status == "STOPPED":
                    state, note = "stopped", "Stopped by administrator"
                    break
                bucket_counts[bucket(result.status)] += 1
                self.store.add_result(run_id, index, target.name, target.port, result.status,
                                      result.detail, result.attempts, result.screenshot)
                # Every result is sent immediately, including WEB_OK.
                # A failed port in the middle of five successes is never hidden.
                self.progress(messages,progress_message(index, target, result,
                                           bucket_counts, len(targets)))
                policy = settings.get("SCREENSHOT_SEND", "on_error")
                if result.screenshot and policy != "none" and result.status != "WEB_OK":
                    self.send_photo(result.screenshot,
                                    f"📸 #{run_id} | {getattr(target, 'source_name', '')} | {target.name[:80]} | {target.port} | {result.status}")
                if result.status in ACCOUNT_STATES and settings.get("STOP_ON_ACCOUNT_ISSUE") == "true":
                    state, note = "account_attention", result.status
                    self.tell("🛑 آزمون متوقف شد: مشکل حساب یا ورود Google.\n"
                              "این خطا نشانه خراب بودن IP نیست. لطفاً در مرورگر وضعیت حساب را بررسی کنید.")
                    break
                if index < len(targets):
                    delay = float(settings["PAUSE"])
                    if self._stop.wait(delay):
                        state, note = "stopped", "Stopped by administrator"
                        break
        except Exception as exc:
            state, note = "error", type(exc).__name__
            self.tell(f"⚠️ آزمون با خطای سیستمی {note} متوقف شد. نتیجه قبلی ذخیره است.")
        finally:
            self.store.finish_run(run_id, state, note)
            entries = self.store.run_entries(run_id)
            stats = summary({"total": len(targets)}, entries)
            self.progress(messages,f"🏁 تست جمنای #{run_id}\nوضعیت: {state}\n{stats.done}/{stats.total}")
            self.charts(gemini_images(entries,run_id),f"📊 جمنای #{run_id}")
            self.tell(
                f"✨ گزارش جمنای #{run_id}\nوضعیت: {state}\n"
                f"🧪 تست‌شده: {stats.done}/{stats.total}\n"
                f"✅ سالم (WEB_OK): {stats.ok}\n"
                f"🚫 محدودیت منطقه‌ای: {stats.blocked}\n"
                f"⚠️ خطا/نیازمند بررسی: {stats.review}\n"
                f"⏳ تست‌نشده: {stats.pending}\n"
                "📊 فهرست تک‌تک پورت‌ها در بخش گزارش‌ها.",
                report_buttons("g",run_id,entries)
            )

    def start_login(self) -> tuple[bool, str]:
        import subprocess
        from .config import PROFILE_DIR
        with self._lock:
            if self.running:
                return False, "ابتدا آزمون جاری را متوقف کنید."
            if self.login_active:
                return True, "مرورگر ورود Google همین حالا باز است."
            self._login_proc = subprocess.Popen(
                ["/usr/bin/google-chrome", f"--user-data-dir={PROFILE_DIR}",
                 "--no-first-run", "--no-proxy-server", "--no-sandbox", "--new-window",
                 "https://gemini.google.com/app"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, ("🔐 مرورگر بدون پروکسی باز شد. از noVNC و SSH tunnel وارد شوید؛ "
                          "بعد از ورود «بستن مرورگر» را بزنید تا پروفایل ذخیره شود.")

    def stop_login(self) -> str:
        import os
        import signal
        with self._lock:
            if not self.login_active:
                return "پنجره ورود باز نیست."
            proc = self._login_proc
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self._login_proc = None
            return "✅ مرورگر بسته شد؛ نشست Google روی دیسک کانتینر ذخیره می‌ماند."

    def maybe_schedule(self) -> bool:
        minutes = int(self.store.get("SCHEDULE_MINUTES"))
        if minutes == 0 or self.running or self.login_active:
            return False
        now = time.monotonic()
        # Restart of container must not launch a cycle immediately.
        if not self._last_scheduled:
            self._last_scheduled = now
            return False
        if now - self._last_scheduled < minutes * 60:
            return False
        self._last_scheduled = now
        started, message = self.start(scheduled=True)
        if not started:
            self.tell(message)
        return started
