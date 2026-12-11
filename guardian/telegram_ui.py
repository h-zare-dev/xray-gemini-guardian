"""Native Telegram styles and public custom emoji with runtime fallback."""
import os
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton

# Public packs: https://t.me/addemoji/oooemojiAI and https://t.me/addemoji/EmojiTechPack2
DEFAULT_ICONS = {"gemini": "5309976928285915263", "speed": "5080559991744627388"}
_custom_enabled = True


def disable_custom():
    global _custom_enabled
    _custom_enabled = False


def icon_id(kind):
    if not _custom_enabled or os.getenv("GUARDIAN_CUSTOM_EMOJI", "0") == "0":
        return None
    value = os.getenv("GUARDIAN_" + kind.upper() + "_EMOJI_ID", DEFAULT_ICONS.get(kind,"")).strip()
    return value if value.isascii() and value.isdigit() and len(value)<=20 else None


def appearance(label, action=""):
    """All buttons use one of Telegram's three native styles.

    Green = execute/enable/save/selected; blue = navigation/read/edit;
    red = destructive/stop/disable. Never infer danger from a report result.
    """
    if action == "run:stop" or action.startswith(("v:confirmdelete:", "v:delete:", "v:remove:", "v:confirmport:", "v:pdelete:", "s:confirmdelete:", "s:delete:", "login:close")) or label.startswith(("🛑", "⏹", "🗑", "🔴")):
        return "danger", None
    if label.startswith(("🔙", "🏠", "◀️", "▶️", "❌")) or action == "noop" or "انصراف" in label:
        return "primary", None
    if action.startswith("retry:"):
        op=action.split(":")[3]
        if op in {"open","run"}:
            return "success","speed" if action.startswith("retry:q:") else "gemini"
        return ("success" if label.startswith("☑️") else "primary"),None
    if action.startswith(("reports", "q:latest", "q:history", "q:report:", "q:chart:", "q:bars:", "q:csv:", "q:trend:", "q:details:", "evidence:")) or label.startswith(("📊", "📈", "📚", "📋 گزارش", "📋 آخرین گزارش", "🖼", "📄")):
        return "primary", None
    if label.startswith(("☑️", "✅", "🟢", "➕")) or action in {"schedule:selected","q:scope:selected","login","login:open","groups:q:home","groups:g:home","schedule","q:schedule"}:
        return "success", None
    if action.startswith(("groups:q:", "groups:g:")):
        group=action.rsplit(":",1)[1]
        return ("success" if group in {"quick","standard","deep","answer","retry","photos","account"} else "primary"),None
    if action.startswith(("settings", "q:settings", "q:edit:", "sched:", "schedule:", "spick:", "q:spick:", "q:scope:")) or label.startswith(("⚙️", "📅")):
        return "primary", None
    if action.startswith(("run:", "q:run:", "q:mode:", "test:", "pick:", "q:pick:")) or label.startswith(("🚀","✨")):
        return "success", "gemini" if label.startswith("✨") else "speed" if label.startswith("🚀") else None
    return "primary", None


def strip_icon(label):
    for prefix in ("🚀 ", "✨ ", "📊 ", "📋 ", "📈 ", "📚 "):
        if label.startswith(prefix):
            return label[len(prefix):]
    return label


def button_args(label, action="", custom=True):
    style, kind = appearance(label, action)
    icon = icon_id(kind) if kind and custom else None
    return dict(text=label, style=style, icon_custom_emoji_id=icon)


def markup(*rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(callback_data=action, **button_args(label,action))
                                  for label,action in row] for row in rows if row])


def reply_button(label):
    return KeyboardButton(**button_args(label))


def has_custom(keyboard):
    return bool(keyboard and any(b.icon_custom_emoji_id for row in
               getattr(keyboard,"inline_keyboard",getattr(keyboard,"keyboard",())) for b in row))


def plain_markup(keyboard):
    """Retry native button styling without a custom emoji if Telegram rejects it."""
    rows=[]
    for row in keyboard.inline_keyboard:
        out=[]
        for button in row:
            data=button.to_dict()
            data.pop("icon_custom_emoji_id",None)
            out.append(InlineKeyboardButton.de_json(data,None))
        rows.append(out)
    return InlineKeyboardMarkup(rows)
