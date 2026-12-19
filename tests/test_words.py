from decimal import Decimal

import pytest

from billing.words import rupees_in_words


@pytest.mark.parametrize("amount, words", [
    ("0", "Rupees Zero Only"),
    ("0.00", "Rupees Zero Only"),
    ("1", "Rupees One Only"),
    ("15", "Rupees Fifteen Only"),
    ("21", "Rupees Twenty-One Only"),
    ("20", "Rupees Twenty Only"),
    ("99", "Rupees Ninety-Nine Only"),
    ("100", "Rupees One Hundred Only"),
    ("101", "Rupees One Hundred One Only"),
    ("999", "Rupees Nine Hundred Ninety-Nine Only"),
    ("1000", "Rupees One Thousand Only"),
    ("1001", "Rupees One Thousand One Only"),
    ("21150", "Rupees Twenty-One Thousand One Hundred Fifty Only"),
    ("100000", "Rupees One Lakh Only"),
    ("150000", "Rupees One Lakh Fifty Thousand Only"),
    ("1234567", "Rupees Twelve Lakh Thirty-Four Thousand Five Hundred Sixty-Seven Only"),
    ("10000000", "Rupees One Crore Only"),
    ("837.50", "Rupees Eight Hundred Thirty-Seven and Fifty Paise Only"),
    ("0.05", "Rupees Zero and Five Paise Only"),
    ("0.99", "Rupees Zero and Ninety-Nine Paise Only"),
    ("1.01", "Rupees One and One Paise Only"),
    ("99999999.99", "Rupees Nine Crore Ninety-Nine Lakh Ninety-Nine Thousand Nine Hundred Ninety-Nine and Ninety-Nine Paise Only"),
    ("999999999.99", "Rupees Ninety-Nine Crore Ninety-Nine Lakh Ninety-Nine Thousand Nine Hundred Ninety-Nine and Ninety-Nine Paise Only"),
])
def test_rupees_in_words(amount, words):
    assert rupees_in_words(Decimal(amount)) == words


def test_rounds_half_up_to_paise():
    assert rupees_in_words(Decimal("1.005")) == "Rupees One and One Paise Only"
    assert rupees_in_words(Decimal("1.004")) == "Rupees One Only"


@pytest.mark.parametrize("amount", ["-1", "-0.01", "1000000000", "1000000000.00", "5000000000"])
def test_out_of_range_raises(amount):
    with pytest.raises(ValueError):
        rupees_in_words(Decimal(amount))
