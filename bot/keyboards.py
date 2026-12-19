"""Keyboard definitions for the bot (labels follow the user's language)."""

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from bot.language import is_hindi

FARMER_BUTTONS = (
    ("उपकरण बुक करें", "Book Equipment", "book:start"),
    ("आवाज़ से बुकिंग", "Voice Booking", "book:voice"),
    ("मेरी बुकिंग", "My Bookings", "menu:bookings"),
    ("बिल और भुगतान", "Bills and Payments", "menu:bills"),
    ("भाषा", "Language", "menu:language"),
    ("मदद", "Help", "menu:help"),
)

OPERATOR_BUTTONS = (
    ("आज के काम", "Today's Jobs", "menu:jobs"),
    ("काम शुरू करें", "Start Job", "menu:start_job"),
    ("काम पूरा करें", "Complete Job", "menu:complete_job"),
    ("खराबी रिपोर्ट करें", "Report Breakdown", "menu:breakdown"),
    ("भाषा", "Language", "menu:language"),
    ("मदद", "Help", "menu:help"),
)


def share_contact_keyboard(language_code: str | None) -> ReplyKeyboardMarkup:
    label = (
        "मेरा फ़ोन नंबर साझा करें"
        if is_hindi(language_code)
        else "Share my phone number"
    )
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(label, request_contact=True)],
            ["English", "हिन्दी"],
        ],
        resize_keyboard=True,
    )


def language_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("English", callback_data="lang:en")],
            [InlineKeyboardButton("हिन्दी", callback_data="lang:hi")],
        ]
    )


def _inline_menu(entries, hindi: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(hindi_label if hindi else english, callback_data=data)]
        for hindi_label, english, data in entries
    ]
    return InlineKeyboardMarkup(rows)


def farmer_menu(language_code: str | None) -> InlineKeyboardMarkup:
    return _inline_menu(FARMER_BUTTONS, is_hindi(language_code))


def operator_menu(language_code: str | None) -> InlineKeyboardMarkup:
    return _inline_menu(OPERATOR_BUTTONS, is_hindi(language_code))
