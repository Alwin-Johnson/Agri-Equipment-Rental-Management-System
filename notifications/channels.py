from abc import ABC, abstractmethod


class Channel(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        """The channel's name."""

    @abstractmethod
    def send(self, chat_id_or_phone: str, text: str) -> bool:
        """Send a message to the given recipient."""


class TelegramChannel(Channel):
    name = "telegram"

    def send(self, chat_id_or_phone: str, text: str) -> bool:
        raise NotImplementedError("implemented by the bot app")
