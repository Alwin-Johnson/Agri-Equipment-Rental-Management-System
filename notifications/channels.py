from abc import ABC, abstractmethod

import httpx
from django.conf import settings

from .messages import normalize_phone


class ChannelNotConfigured(Exception):
    pass


class Channel(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        """The channel's name."""

    @abstractmethod
    def send(self, chat_id_or_phone: str, text: str) -> bool:
        """Send a message to the given recipient."""


def _send(request):
    try:
        with httpx.HTTPTransport() as transport:
            response = transport.handle_request(request)
            try:
                response.read()
                return response.json() if response.is_success else {}
            finally:
                response.close()
    except Exception:
        # Discard upstream exceptions and bodies, which can echo credentials.
        pass
    raise RuntimeError("The messaging provider could not be reached")


def _timeout():
    return httpx.Timeout(10).as_dict()


def _post(url, payload, *, headers=None):
    # HTTPX's Client logs the full URL at INFO. Telegram puts its token
    # in that URL, so use the transport directly.
    return _send(httpx.Request("POST", url, json=payload, headers=headers, extensions={"timeout": _timeout()}))


class TelegramChannel(Channel):
    name = "telegram"

    def send(self, chat_id, text, reply_markup=None):
        token = settings.TELEGRAM_BOT_TOKEN
        if not token:
            raise ChannelNotConfigured("Telegram bot token not set")
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = _post(f"https://api.telegram.org/bot{token}/sendMessage", payload)
        return isinstance(result, dict) and result.get("ok") is True

    def send_document(self, chat_id, document: bytes, filename: str, caption: str = "") -> bool:
        """Upload a file (for example a bill PDF) with sendDocument. Returns True when Telegram accepted it."""
        token = settings.TELEGRAM_BOT_TOKEN
        if not token:
            raise ChannelNotConfigured("Telegram bot token not set")
        request = httpx.Request(
            "POST", f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": str(chat_id), "caption": caption[:1024]},
            files={"document": (filename, document, "application/pdf")},
            extensions={"timeout": _timeout()},
        )
        result = _send(request)
        return isinstance(result, dict) and result.get("ok") is True


class WhatsAppChannel(Channel):
    name = "whatsapp"

    def send(
        self,
        phone,
        text,
        *,
        template_name=None,
        language="hi",
        body_parameters=(),
        reply_markup=None,
    ):
        token = settings.WHATSAPP_TOKEN
        phone_id = settings.WHATSAPP_PHONE_NUMBER_ID
        if not token or not phone_id:
            raise ChannelNotConfigured("WhatsApp Cloud API credentials not set")

        number = normalize_phone(phone)
        if not number:
            return False
        payload = {"messaging_product": "whatsapp", "to": f"91{number}"}
        if template_name:
            template = {"name": template_name, "language": {"code": language}}
            if body_parameters:
                template["components"] = [{
                    "type": "body",
                    "parameters": [{"type": "text", "text": value} for value in body_parameters],
                }]
            payload.update(type="template", template=template)
        else:
            payload.update(type="text", text={"body": text})
        result = _post(
            f"https://graph.facebook.com/v21.0/{phone_id}/messages",
            payload, headers={"Authorization": f"Bearer {token}"},
        )
        return isinstance(result, dict) and bool(result.get("messages"))


def get_channel(name):
    return {"telegram": TelegramChannel, "whatsapp": WhatsAppChannel}[name]()
