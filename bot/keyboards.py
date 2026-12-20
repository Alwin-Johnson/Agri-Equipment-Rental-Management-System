"""Keyboard definitions for the bot (labels follow the user's language)."""

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from bot.language import is_hindi, pick

FARMER_BUTTONS = (
    ("उपकरण बुक करें", "Book Equipment", "menu:book"),
    ("आवाज़ से बुकिंग", "Voice Booking", "book:voice"),
    ("मेरी बुकिंग", "My Bookings", "menu:bookings"),
    ("मेरी मशीन कहाँ है?", "Where is my machine?", "menu:tracking"),
    ("बिल और भुगतान", "Bills and Payments", "menu:bills"),
    ("औज़ार किराए पर लें", "Rent a tool", "menu:tools"),
    ("मेरे औज़ार", "My tools", "menu:mytools"),
    ("भाषा", "Language", "menu:language"),
    ("मदद", "Help", "menu:help"),
)



def cancel_button(language_code: str | None, callback_data: str = "book:cancel") -> InlineKeyboardButton:
    return InlineKeyboardButton(pick(language_code, "रद्द करें", "Cancel"), callback_data=callback_data)


def back_button(language_code: str | None, callback_data: str = "book:back") -> InlineKeyboardButton:
    return InlineKeyboardButton(pick(language_code, "◀ वापस", "◀ Back"), callback_data=callback_data)


def nav_row(language_code: str | None, back_data: str = "book:back") -> list[InlineKeyboardButton]:
    """Back and Cancel side by side, shown under every booking step."""
    return [back_button(language_code, back_data), cancel_button(language_code)]


def back_only_keyboard(language_code: str | None, callback_data: str = "menu:home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[back_button(language_code, callback_data)]])


def with_back(markup: InlineKeyboardMarkup | None, language_code: str | None, callback_data: str = "menu:home") -> InlineKeyboardMarkup:
    """Add a Back row (to the menu by default) under an existing inline keyboard."""
    rows = [list(row) for row in markup.inline_keyboard] if markup else []
    rows.append([back_button(language_code, callback_data)])
    return InlineKeyboardMarkup(rows)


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


def cancel_only_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([nav_row(language_code)])


def area_unit_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(language_code, "बीघा", "Bigha"), callback_data="book:unit:BIGHA"),
            InlineKeyboardButton(pick(language_code, "एकड़", "Acre"), callback_data="book:unit:ACRE"),
        ],
        nav_row(language_code),
    ])


def when_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(language_code, "आज", "Today"), callback_data="book:when:today"),
            InlineKeyboardButton(pick(language_code, "कल", "Tomorrow"), callback_data="book:when:tomorrow"),
        ],
        [
            InlineKeyboardButton(pick(language_code, "इस हफ्ते", "This week"), callback_data="book:when:this_week"),
            InlineKeyboardButton(pick(language_code, "अगले हफ्ते", "Next week"), callback_data="book:when:next_week"),
        ],
        [InlineKeyboardButton(pick(language_code, "तारीख लिखें", "Type a date"), callback_data="book:when:custom")],
        nav_row(language_code),
    ])


def confirm_booking_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(language_code, "हाँ, बुक करें", "Yes, book"), callback_data="book:confirm"),
            InlineKeyboardButton(pick(language_code, "बदलें", "Change"), callback_data="book:change"),
        ],
        nav_row(language_code),
    ])


def crop_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    from bookings.models import COMMON_CROPS

    buttons = [
        InlineKeyboardButton(pick(language_code, hi, en), callback_data=f"book:crop:pick:{index}")
        for index, (en, hi) in enumerate(COMMON_CROPS)
    ]
    return InlineKeyboardMarkup([
        *(buttons[i:i + 3] for i in range(0, len(buttons), 3)),
        [InlineKeyboardButton(pick(language_code, "कोई फसल नहीं", "No crop"), callback_data="book:crop:skip")],
        [cancel_button(language_code)],
    ])


