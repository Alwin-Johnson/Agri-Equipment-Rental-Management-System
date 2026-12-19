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
    ("बिल और भुगतान", "Bills and Payments", "menu:bills"),
    ("भाषा", "Language", "menu:language"),
    ("मदद", "Help", "menu:help"),
)

OPERATOR_BUTTONS = (
    ("आज के काम", "Today's Jobs", "menu:jobs"),
    ("काम शुरू करें", "Start Job", "menu:start_job"),
    ("काम पूरा करें", "Complete Job", "menu:complete_job"),
    ("खराबी रिपोर्ट करें", "Report Breakdown", "menu:breakdown"),
    ("सौंपे गए काम का विवरण", "Assigned Job Details", "menu:job_details"),
    ("काम की लोकेशन", "Job Location", "menu:location"),
    ("डीज़ल दर्ज करें", "Record Diesel", "menu:diesel"),
    ("उपकरण बाहर दें", "Tool Checkout", "menu:tool_out"),
    ("उपकरण वापस लें", "Tool Return", "menu:tool_in"),
    ("लेट उपकरण", "Overdue Tools", "menu:overdue"),
    ("भाषा", "Language", "menu:language"),
    ("मदद", "Help", "menu:help"),
)


def cancel_button(language_code: str | None, callback_data: str = "book:cancel") -> InlineKeyboardButton:
    return InlineKeyboardButton(pick(language_code, "रद्द करें", "Cancel"), callback_data=callback_data)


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


def cancel_only_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[cancel_button(language_code)]])


def area_unit_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(language_code, "बीघा", "Bigha"), callback_data="book:unit:BIGHA"),
            InlineKeyboardButton(pick(language_code, "एकड़", "Acre"), callback_data="book:unit:ACRE"),
        ],
        [cancel_button(language_code)],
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
        [cancel_button(language_code)],
    ])


def confirm_booking_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(language_code, "हाँ, बुक करें", "Yes, book"), callback_data="book:confirm"),
            InlineKeyboardButton(pick(language_code, "बदलें", "Change"), callback_data="book:change"),
        ],
        [cancel_button(language_code)],
    ])


def crop_keyboard(language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(pick(language_code, "छोड़ें", "Skip"), callback_data="book:crop:skip")],
        [cancel_button(language_code)],
    ])


def job_confirmation_keyboard(job_id: int, language_code: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(language_code, "सही है", "Confirm"), callback_data=f"job:ok:{job_id}"),
            InlineKeyboardButton(pick(language_code, "गलत है", "Dispute"), callback_data=f"job:bad:{job_id}"),
        ],
    ])


def operator_cancel_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[cancel_button(lang, "op:cancel")]])


def meter_confirmation_keyboard(prefix: str, lang: str) -> InlineKeyboardMarkup:
    return yes_no_keyboard(lang, f"{prefix}:yes", f"{prefix}:no")


def yes_no_keyboard(lang: str, yes_data: str, no_data: str) -> InlineKeyboardMarkup:
    """Two-way decision used by the diesel and tool conversations."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(lang, "हाँ", "Yes"), callback_data=yes_data),
            InlineKeyboardButton(pick(lang, "नहीं", "No"), callback_data=no_data),
        ],
        [cancel_button(lang, "op:cancel")],
    ])


def back_cancel_keyboard(lang: str, back_data: str) -> InlineKeyboardMarkup:
    """Go back one step or abandon the current flow."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(pick(lang, "पीछे", "Back"), callback_data=back_data),
            cancel_button(lang, "op:cancel"),
        ],
    ])
