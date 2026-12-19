"""Hindi/English text selection shared by the bot handlers."""


def is_hindi(language_code: str | None) -> bool:
    return bool(language_code) and language_code.lower().startswith("hi")


def pick(language_code: str | None, hindi: str, english: str) -> str:
    return hindi if is_hindi(language_code) else english
