"""Native Telegram button styles, optional owner-provided custom emoji."""
import os
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton


def icon_id(kind):
    value = os.getenv("GUARDIAN_" + kind.upper() + "_EMOJI_ID", "").strip()
    return value if value.isascii() and value.isdigit() and len(value)<=20 else None


def appearance(label, action=""):
    # Danger denotes destructive actions, not ordinary navigation.
    if action == "run:stop" or action.startswith(("v:confirmdelete:", "v:delete:", "v:remove:", "v:confirmport:", "v:pdelete:", "s:confirmdelete:", "s:delete:")) or label.startswith(("🛑", "⏹", "🗑", "🔴")):
        return "danger", None
    if label.startswith("🚀"):
        return "primary", "speed"
    if label.startswith("✨"):
        return "success", "gemini"
    if label.startswith(("🟢", "✅", "➕", "☑️")):
        return "success", None
    if label.startswith(("📊", "📈", "🖼", "📄", "🔄", "🔗", "📡", "⚙️")):
        return "primary", None
    return None, None


def button_args(label, action="", custom=True):
    style, kind = appearance(label, action)
    icon = icon_id(kind) if kind and custom else None
    if icon:
        label = label.removeprefix("🚀 ").removeprefix("✨ ")
    return dict(text=label, style=style, icon_custom_emoji_id=icon)


def markup(*rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(callback_data=action, **button_args(label,action))
                                  for label,action in row] for row in rows if row])


def reply_button(label):
    # Keep reply text stable so navigation can recognize it.
    style, _ = appearance(label)
    return KeyboardButton(text=label,style=style)
