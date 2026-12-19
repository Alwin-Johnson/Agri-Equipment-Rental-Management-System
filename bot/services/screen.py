"""Edit-in-place screens: a tapped inline button turns its message into the next step.

`track_update` (a TypeHandler in group -1) records which message the user just tapped.
`show` edits that message when it can, and sends a new one otherwise. Presentation only:
handlers keep their logic and just call `show` instead of `bot.send_message`.
"""

import logging

from telegram import InlineKeyboardMarkup, Message, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)

TAPPED = "screen_tapped"  # (chat_id, message_id) of the tapped bot text message, this update only
LAST_PROMPT = "screen_last_prompt"  # (chat_id, message_id) of the newest message that has inline buttons
_UNSET = object()
TOUCHED = "screen_touched"  # message id shown during this update (never strip its keyboard)


def _chat_data(context) -> dict | None:
    data = getattr(context, "chat_data", None)
    return data if isinstance(data, dict) else None


async def track_update(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remember the tapped message (if it is a bot text message) and reset per-update state."""
    data = _chat_data(context)
    if data is None or not isinstance(update, Update):
        return
    data.pop(TAPPED, None)
    data.pop(TOUCHED, None)
    query = update.callback_query
    message = query.message if query else None
    if isinstance(message, Message) and message.text and message.from_user and message.from_user.is_bot:
        data[TAPPED] = (message.chat_id, message.message_id)


async def strip_stale_keyboard(context, chat_id: int) -> None:
    """Remove the inline buttons of the previous prompt so they cannot be tapped any more."""
    data = _chat_data(context)
    if data is None:
        return
    last = data.get(LAST_PROMPT)
    if not last or last[0] != chat_id or last[1] == data.get(TOUCHED):
        return
    data.pop(LAST_PROMPT, None)
    try:
        await context.bot.edit_message_reply_markup(chat_id=chat_id, message_id=last[1], reply_markup=None)
    except TelegramError:
        pass


def _remember(data: dict | None, message, reply_markup, chat_id: int, fallback_id: int | None = None) -> None:
    if data is None:
        return
    message_id = getattr(message, "message_id", None)
    if not isinstance(message_id, int):
        message_id = fallback_id
    if message_id is None:
        return
    data[TOUCHED] = message_id
    if isinstance(reply_markup, InlineKeyboardMarkup):
        data[LAST_PROMPT] = (chat_id, message_id)
    else:
        data.pop(LAST_PROMPT, None)


async def show(context, *, chat_id: int, text: str, reply_markup=_UNSET, **kwargs):
    """Edit the tapped message into this screen, or send a new message when editing is not possible.

    Edits only when the tapped message is in the same chat and the markup is inline (or none);
    reply keyboards cannot be attached by editing. The tapped message is used once per update,
    so a second `show` in the same handler is sent below it. Returns the resulting Message.
    """
    data = _chat_data(context)
    tapped = data.pop(TAPPED, None) if data is not None else None
    if reply_markup is not _UNSET:
        kwargs["reply_markup"] = reply_markup
    else:
        reply_markup = None
    can_edit = reply_markup is None or isinstance(reply_markup, InlineKeyboardMarkup)
    if tapped and tapped[0] == chat_id and can_edit:
        try:
            result = await context.bot.edit_message_text(
                chat_id=chat_id, message_id=tapped[1], text=text, **kwargs
            )
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                _remember(data, None, reply_markup, chat_id, tapped[1])
                return None
            logger.info("Edit failed (%s); sending a new message instead", type(exc).__name__)
        except TelegramError as exc:
            logger.info("Edit failed (%s); sending a new message instead", type(exc).__name__)
        else:
            _remember(data, result, reply_markup, chat_id, tapped[1])
            return result
    await strip_stale_keyboard(context, chat_id)
    message = await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)
    _remember(data, message, reply_markup, chat_id)
    return message
