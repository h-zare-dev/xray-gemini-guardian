"""Shared report actions for scheduled and manual reports."""
from .telegram_ui import markup
from .retest import eligible
from .lifecycle import safe_photo

def report_buttons(kind,rid,rows,settings=None):
    result=[]
    if any(eligible(row,kind,settings) for row in rows):
        result.append([("🚀 تست مجدد سرعت" if kind=="q" else "✨ تست مجدد جمنای",f"retry:{kind}:{rid}:open:0")])
    if kind=="q":
        result.append([("🖼 گزارش تصویری",f"q:chart:{rid}:all"),("📋 جزئیات نتایج",f"q:details:{rid}")])
        result.append([("📄 دانلود CSV",f"q:csv:{rid}"),("📚 تاریخچه","q:history")])
    else:
        n=sum(bool(safe_photo(row.get("screenshot"))) for row in rows if eligible(row,"g"))
        if any(eligible(row,"g") for row in rows):
            result.append([(f"📸 اسکرین‌شات خطاها ({n})",f"evidence:{rid}:list:0")])
        result.append([("📄 دانلود CSV",f"reports:csv:{rid}"),("📚 تاریخچه","reports:history")])
    result.append([("🏠 منوی اصلی","home")])
    return markup(*result)
