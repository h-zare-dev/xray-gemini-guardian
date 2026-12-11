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
    if not _custom_enabled or os.getenv("GUARDIAN_CUSTOM_EMOJI", "1") == "0":
        return None
    value = os.getenv("GUARDIAN_" + kind.upper() + "_EMOJI_ID", DEFAULT_ICONS.get(kind,"")).strip()
    return value if value.isascii() and value.isdigit() and len(value)<=20 else None


def appearance(label, action=""):
    if action == "run:stop" or action.startswith(("v:confirmdelete:", "v:delete:", "v:remove:", "v:confirmport:", "v:pdelete:", "s:confirmdelete:", "s:delete:")) or label.startswith(("🛑", "⏹", "🗑", "🔴")):
        return "danger", None
    if action.startswith("retry:"):
        return ("success","speed" if action.startswith("retry:q:") else "gemini") if action.split(":")[3] in {"open","run"} else ("success" if label.startswith("☑️") else None,None)
    # Reports stay blue, even when Gemini/speed is in the label.
    if action.startswith(("reports", "q:latest", "q:history", "q:report:", "q:chart:", "q:bars:", "q:csv:", "q:trend:", "q:details:", "evidence:")) or label.startswith(("📊", "📈", "📚", "📋 گزارش", "📋 آخرین گزارش", "🖼", "📄")):
        kind = "gemini" if ("Gemini" in label or "جمنای" in label) else "speed" if "سرعت" in label else None
        return "primary", kind
    # Settings/scheduling use the neutral client theme, not a test color.
    if action.startswith(("settings", "q:settings", "q:edit:", "q:schedule", "schedule", "sched:", "groups:")) or label.startswith(("⚙️", "📅")):
        return None, None
    if label.startswith("🚀"):
        return "success", "speed"
    if label.startswith("✨"):
        return "success", "gemini"
    if label.startswith(("🟢", "✅", "➕", "☑️")):
        return "success", None
    if label.startswith(("🔄", "🔗", "📡")):
        return "primary", None
    return None, None


def strip_icon(label):
    for prefix in ("🚀 ", "✨ ", "📊 ", "📋 ", "📈 ", "📚 "):
        if label.startswith(prefix):
            return label[len(prefix):]
    return label


def button_args(label, action="", custom=True):
    style, kind = appearance(label, action)
    icon = icon_id(kind) if kind and custom else None
    return dict(text=strip_icon(label) if icon else label, style=style, icon_custom_emoji_id=icon)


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
            if data.pop("icon_custom_emoji_id",None):
                if button.callback_data and button.callback_data.startswith(("reports","q:latest","q:history")):
                    prefix="📊 "
                else:
                    prefix="🚀 " if button.callback_data and (button.callback_data.startswith("q:") or button.callback_data.startswith("test:q:") or button.callback_data.startswith("retry:q:")) else "✨ "
                data["text"]=prefix+data["text"]
            out.append(InlineKeyboardButton.de_json(data,None))
        rows.append(out)
    return InlineKeyboardMarkup(rows)
