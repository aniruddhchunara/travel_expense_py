from decimal import Decimal
import pytest

from backend.services.money import convert_to_base
from backend.services.settler import calculate_net_balances, simplify_debts
from backend.services.splitter import split_equal, split_exact, split_percent


def test_split_equal_preserves_total() -> None:
    shares = split_equal(Decimal("100.00"), [1, 2, 3])
    assert sum(shares.values()) == Decimal("100.00")
    assert shares[1] == Decimal("33.34")


def test_split_percent_validates_sum() -> None:
    with pytest.raises(ValueError):
        split_percent(Decimal("200.00"), {1: Decimal("50"), 2: Decimal("40")})

    shares = split_percent(Decimal("200.00"), {1: Decimal("60"), 2: Decimal("40")})
    assert shares == {1: Decimal("120.00"), 2: Decimal("80.00")}


def test_split_exact_rejects_mismatch() -> None:
    with pytest.raises(ValueError):
        split_exact(Decimal("500.00"), {1: Decimal("200.00"), 2: Decimal("200.00")})


def test_convert_to_base_fx_snapshot() -> None:
    converted = convert_to_base(Decimal("45.50"), Decimal("91.24500000"))
    assert converted == Decimal("4151.65")


def test_balances_and_debt_simplification() -> None:
    expenses = [
        (1, Decimal("900.00"), {1: Decimal("300.00"), 2: Decimal("300.00"), 3: Decimal("300.00")}),
        (2, Decimal("300.00"), {1: Decimal("150.00"), 2: Decimal("150.00")}),
    ]
    balances = calculate_net_balances([1, 2, 3], expenses, [])
    transfers = simplify_debts(balances)

    assert sum(balances.values()) == Decimal("0.00")
    assert transfers == [(3, 1, Decimal("300.00")), (2, 1, Decimal("150.00"))]


def test_splitter_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        split_equal(Decimal("100.00"), [1, 1, 2])
    with pytest.raises(ValueError, match="negative"):
        split_equal(Decimal("-50.00"), [1, 2])
    with pytest.raises(ValueError, match="negative"):
        split_exact(Decimal("-50.00"), {1: Decimal("25.00"), 2: Decimal("25.00")})
    with pytest.raises(ValueError, match="negative"):
        split_percent(Decimal("100.00"), {1: Decimal("120"), 2: Decimal("-20")})


def test_settler_validates_members_and_balance() -> None:
    with pytest.raises(ValueError, match="not a member"):
        calculate_net_balances([1, 2], [(99, Decimal("100.00"), {1: Decimal("100.00")})], [])
    with pytest.raises(ValueError, match="sum to 0.00"):
        simplify_debts({1: Decimal("100.00"), 2: Decimal("-50.00")})