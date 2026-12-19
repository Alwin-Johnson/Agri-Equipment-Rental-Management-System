"""Rupee amounts in words, Indian numbering (lakh, crore)."""

from decimal import ROUND_HALF_UP, Decimal

_ONES = (
    "Zero One Two Three Four Five Six Seven Eight Nine Ten Eleven Twelve Thirteen Fourteen Fifteen "
    "Sixteen Seventeen Eighteen Nineteen"
).split()
_TENS = "_ _ Twenty Thirty Forty Fifty Sixty Seventy Eighty Ninety".split()
_LIMIT = 10**9  # 100 crore


def _below_100(n: int) -> str:
    if n < 20:
        return _ONES[n]
    tens, ones = divmod(n, 10)
    return _TENS[tens] + (f"-{_ONES[ones]}" if ones else "")


def _below_1000(n: int) -> str:
    hundreds, rest = divmod(n, 100)
    parts = []
    if hundreds:
        parts.append(f"{_ONES[hundreds]} Hundred")
    if rest:
        parts.append(_below_100(rest))
    return " ".join(parts)


def _integer_in_words(n: int) -> str:
    if n == 0:
        return "Zero"
    parts = []
    for size, name in ((10**7, "Crore"), (10**5, "Lakh"), (10**3, "Thousand")):
        chunk, n = divmod(n, size)
        if chunk:
            parts.append(f"{_below_100(chunk)} {name}")
    if n:
        parts.append(_below_1000(n))
    return " ".join(parts)


def rupees_in_words(amount: Decimal) -> str:
    """Return e.g. "Rupees Twenty-One Thousand One Hundred Fifty Only".

    Rounds to paise (half up). Raises ValueError for negative amounts or 100 crore and above.
    """
    value = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if value < 0:
        raise ValueError("amount cannot be negative")
    if value >= _LIMIT:
        raise ValueError("amount must be below 100 crore")
    rupees, paise = divmod(int(value * 100), 100)
    text = f"Rupees {_integer_in_words(rupees)}"
    if paise:
        text += f" and {_below_100(paise)} Paise"
    return text + " Only"
