from decimal import Decimal

import pytest

from app.accounting import sum_latest_cash_balances_eur


def test_sum_latest_eur_cash_balance_per_account_type():
    balances = [
        {"account_type": "Verrechnungskonto", "balance": {"value": "101865.98", "unit": "EUR"}},
        {"account_type": "Tagesgeld PLUS-Konto", "balance": {"value": "0.03", "unit": "EUR"}},
        {"account_type": "Girokonto", "balance": {"value": "106.03", "unit": "EUR"}},
        # Older records must not be added to the latest values for the same account type.
        {"account_type": "Verrechnungskonto", "balance": {"value": "99636.35", "unit": "EUR"}},
    ]

    total, errors = sum_latest_cash_balances_eur(balances)

    assert total == Decimal("101972.04")
    assert errors == []


def test_sum_latest_eur_available_cash_for_verrechnungskonto():
    balances = [
        {
            "account_type": "Verrechnungskonto",
            "balance": {"value": "101865.98", "unit": "EUR"},
            "available_cash_amount": {"value": "101000.00", "unit": "EUR"},
        },
        {"account_type": "Tagesgeld PLUS-Konto", "balance": {"value": "0.03", "unit": "EUR"}},
        {"account_type": "Girokonto", "balance": {"value": "106.03", "unit": "EUR"}},
        {
            "account_type": "Verrechnungskonto",
            "balance": {"value": "99636.35", "unit": "EUR"},
            "available_cash_amount": {"value": "99000.00", "unit": "EUR"},
        },
    ]

    total, errors = sum_latest_cash_balances_eur(
        balances,
        use_available_cash_for_verrechnungskonto=True,
    )

    assert total == Decimal("101106.06")
    assert errors == []


@pytest.mark.parametrize("use_available_cash", [False, True])
@pytest.mark.parametrize("optional_types", [(), ("Girokonto",), ("Tagesgeld PLUS-Konto",)])
def test_sum_latest_eur_cash_accepts_absent_optional_accounts(use_available_cash, optional_types):
    balances = [
        {
            "account_type": "Verrechnungskonto",
            "balance": {"value": "100.00", "unit": "EUR"},
            "available_cash_amount": {"value": "90.00", "unit": "EUR"},
        },
        *[
            {"account_type": account_type, "balance": {"value": "5.00", "unit": "EUR"}}
            for account_type in optional_types
        ],
    ]

    total, errors = sum_latest_cash_balances_eur(
        balances, use_available_cash_for_verrechnungskonto=use_available_cash,
    )

    assert total == Decimal("90.00" if use_available_cash else "100.00") + 5 * len(optional_types)
    assert errors == []


def test_sum_latest_eur_cash_requires_verrechnungskonto():
    total, errors = sum_latest_cash_balances_eur([
        {"account_type": "Girokonto", "balance": {"value": "100.00", "unit": "EUR"}},
    ])

    assert total is None
    assert errors == ["Missing cash balance for Verrechnungskonto"]


@pytest.mark.parametrize("account_type", ["Girokonto", "Tagesgeld PLUS-Konto"])
@pytest.mark.parametrize("balance", [{"value": "bad", "unit": "EUR"}, {"value": "5", "unit": "USD"}])
def test_sum_latest_eur_cash_rejects_invalid_optional_account_balance(account_type, balance):
    total, errors = sum_latest_cash_balances_eur([
        {"account_type": "Verrechnungskonto", "balance": {"value": "100", "unit": "EUR"}},
        {"account_type": account_type, "balance": balance},
    ])

    assert total is None
    assert len(errors) == 1
    assert "Cash amount for" in errors[0]


@pytest.mark.parametrize("use_available_cash", [False, True])
@pytest.mark.parametrize("other_cash", ["0.00", "100.00"])
def test_sum_latest_eur_cash_accepts_negative_amounts(use_available_cash, other_cash):
    total, errors = sum_latest_cash_balances_eur(
        [
            {
                "account_type": "Verrechnungskonto",
                "balance": {"value": "-55.62", "unit": "EUR"},
                "available_cash_amount": {"value": "-55.62", "unit": "EUR"},
            },
            {"account_type": "Tagesgeld PLUS-Konto", "balance": {"value": "0.00", "unit": "EUR"}},
            {"account_type": "Girokonto", "balance": {"value": other_cash, "unit": "EUR"}},
        ],
        use_available_cash_for_verrechnungskonto=use_available_cash,
    )

    assert total == Decimal(other_cash) - Decimal("55.62")
    assert errors == []


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "invalid", None])
def test_sum_latest_eur_cash_rejects_invalid_amounts(value):
    total, errors = sum_latest_cash_balances_eur([
        {"account_type": "Verrechnungskonto", "balance": {"value": value, "unit": "EUR"}},
        {"account_type": "Tagesgeld PLUS-Konto", "balance": {"value": "0.00", "unit": "EUR"}},
        {"account_type": "Girokonto", "balance": {"value": "0.00", "unit": "EUR"}},
    ])

    assert total is None
    assert errors == ["Cash amount for Verrechnungskonto is invalid"]